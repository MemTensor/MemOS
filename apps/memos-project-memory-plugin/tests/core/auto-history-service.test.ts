import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { createServer, type Server } from 'node:http';
import { createLocalServer } from '../../src/server/http.ts';
import { PluginService } from '../../src/server/service.ts';

async function fixture(t: TestContext) {
    const dir = await mkdtemp(join(tmpdir(), 'pm-automatic-'));
    const roots = join(dir, 'logs'), root = join(dir, 'project'), data = join(dir, 'data');
    await mkdir(roots); await mkdir(root);
    const open = () => new PluginService(data, { home: dir, codexRoots: [roots] });
    let service = open();
    t.after(async () => { await service.stop(); await rm(dir, {recursive:true,force:true}); });
    service.configure({ apiKey:'fixture', uploadMaxBytes:850 });
    const sent: {session:string; messages:any[]; space:string}[] = [];
    let failOnce = false;
    function mockCloud() {
        service.cloud.call = async (endpoint, input: any) => {
            switch (endpoint) {
            case 'get/memory': return {topic_detail_list:[]} as any;
            case 'get/status': return {status:'completed',memory_views:{project:{open_episode_messages:0,memory_ids:[]}}} as any;
            case 'add/message': {
                sent.push({session:input.conversation_id,messages:input.messages,space:input.space_ids[0]});
                if (failOnce) { failOnce = false; throw new Error('retry'); }
                return {success:true,task_id:'receipt-'+sent.length} as any;
            }
            default: throw new Error('unexpected '+endpoint);
            }
        };
    }
    mockCloud();
    const time = (hour:number, second = 0) => {
        const d=new Date(); d.setUTCDate(d.getUTCDate()-1); d.setUTCHours(hour,0,second,0); return d.toISOString();
    };
    for (const [id,hours] of [['A',[9,11]],['B',[10]]] as const) {
        const rows: object[] = [{type:'session_meta',timestamp:time(hours[0]),payload:{id,cwd:root,source:'cli'}}];
        for (const h of hours) {
            const key=id+h;
            rows.push({type:'event_msg',timestamp:time(h,1),payload:{type:'task_started',turn_id:key}},
                {type:'response_item',timestamp:time(h,2),payload:{type:'message',id:key,role:'user',content:key+'甲'.repeat(100)}},
                {type:'response_item',timestamp:time(h,3),payload:{type:'message',id:key+'r',role:'assistant',phase:'final_answer',content:key+'乙'.repeat(100)}},
                {type:'event_msg',timestamp:time(h,4),payload:{type:'task_complete',turn_id:key}});
        }
        await writeFile(join(roots,'rollout-'+id+'.jsonl'),rows.map(row=>JSON.stringify(row)).join('\n')+'\n');
    }
    return {get service(){return service;},root,roots,time,sent,
        bind: (id:string) => service.bindProject({root,agentType:'codex-cli',spaceId:id}),
        failNext(){failOnce=true;},async reopen(){await service.stop();service=open();mockCloud();}};
}

test('new binding durably schedules once, resumes after restart, and uploads whole sessions in original order with original chat_time', async t => {
    const f=await fixture(t);
    await f.bind('one'); await f.bind('one');
    assert.equal(f.sent.length,0);
    assert.equal(f.service.store.rows('SELECT id FROM auto_history_jobs').length,1);
    await f.reopen();
    for(let i=0;i<5;i++) await f.service.sync();
    const messages=f.sent.flatMap(batch=>batch.messages);
    assert.deepEqual(messages.map(m=>m.content.slice(0,2)),['A9','A9','A1','A1','B1','B1']);
    assert.deepEqual(messages.map(m=>m.chat_time),[f.time(9,2),f.time(9,3),f.time(11,2),f.time(11,3),f.time(10,2),f.time(10,3)]);
    const count=f.sent.length;
    await f.reopen(); await f.service.sync(); assert.equal(f.sent.length,count);
    await f.bind('two'); await f.service.sync();
    assert.deepEqual(f.sent.slice(count).flatMap(b=>b.messages.map(()=>b.space)),Array(6).fill('two'));
});

test('history retry holds the next session across restart while new live uploads take precedence',async t=>{
    const f=await fixture(t);
    const bound=await f.bind('one'); f.failNext();
    await f.service.sync();
    assert.equal(f.sent.length,1);
    const first=f.sent[0]!;
    await f.reopen(); await f.service.sync(); assert.equal(f.sent.length,1);
    // An independently completed live turn can upload while the history retry is waiting.
    const s=f.service.store.registerSession({agentType:'codex-cli',nativeSessionId:'live-session',cwd:f.root});
    f.service.store.startTurn(s.id,'now');
    f.service.store.capture(s.id,[{sourceId:'live-message',raw:{timestamp:new Date().toISOString(),role:'user',content:'live-message'}}]);
    f.service.store.finalizeTurn(s.id,'now');
    f.service.store.db.exec("UPDATE batch_deliveries SET nextRunAt=0 WHERE status='pending'");
    await f.service.sync();
    assert.equal(f.sent[1]!.messages[0].content,'live-message');
    assert.deepEqual(f.sent[2],first);
    assert.equal(f.sent.at(-1)!.messages[0].content.slice(0,2),'B1');
    f.service.unbind(bound.scopeId,'one');
    assert.equal(f.service.store.rows('SELECT id FROM auto_history_jobs').length,0);
});

test('a job registration error rolls the binding back',async t=>{
    const f=await fixture(t);
    f.service.store.db.exec("CREATE TRIGGER fail_job BEFORE INSERT ON auto_history_jobs BEGIN SELECT RAISE(ABORT,'fixture job failure'); END");
    await assert.rejects(f.bind('one'),/fixture job failure/);
    assert.equal(f.service.store.row("SELECT spaceId FROM bindings WHERE spaceId='one'"),undefined);
});

test('background processing admits a live turn while a session is being prepared and cancels the unbound target', {timeout:10000}, async t => {
    const f = await fixture(t);
    let started!: () => void, resume!: () => void;
    const preparing = new Promise<void>(resolve => { started = resolve; });
    const release = new Promise<void>(resolve => { resume = resolve; });
    const original = f.service.history.materializeSelected.bind(f.service.history);
    t.mock.method(f.service.history,'materializeSelected',async (...args: Parameters<typeof original>) => {
        started();
        await release;
        return original(...args);
    });
    const scope = await f.bind('one');
    f.service.start();
    try {
        await preparing;
        const session = f.service.store.registerSession({agentType:'codex-cli',nativeSessionId:'live',cwd:f.root});
        f.service.store.startTurn(session.id,'now');
        f.service.store.capture(session.id,[{sourceId:'live',raw:{timestamp:new Date().toISOString(),role:'user',content:'live'}}]);
        f.service.store.finalizeTurn(session.id,'now');
        await t.waitFor(() => assert.deepEqual(f.sent.flatMap(b=>b.messages.map(m=>m.content)), ['live']), {timeout:5000});
        f.service.unbind(scope.scopeId,'one');
    } finally { resume(); }
    await f.service.sync();
    assert.deepEqual(f.sent.flatMap(b=>b.messages.map(m=>m.content)), ['live']);
    assert.equal(f.service.store.row('SELECT 1 FROM auto_history_sessions'),undefined);
});

test('a new binding freezes the project-wide turn cap, and one large session spans multiple reader groups', async t => {
    const f = await fixture(t);
    const rows: object[] = [{type:'session_meta',timestamp:f.time(16),payload:{id:'many',cwd:f.root,source:'cli'}}];
    for (let n = 0; n < 40; n++) {
        const key = 'turn-'+n, time = f.time(16,n);
        rows.push({type:'event_msg',timestamp:time,payload:{type:'task_started',turn_id:key}},
            {type:'response_item',timestamp:time,payload:{type:'message',id:key,role:'user',content:key}},
            {type:'event_msg',timestamp:time,payload:{type:'task_complete',turn_id:key}});
    }
    await writeFile(join(f.roots,'rollout-many.jsonl'),rows.map(row=>JSON.stringify(row)).join('\n')+'\n');
    f.service.configure({historyTurnLimit:34, uploadMaxBytes:39000});
    await f.bind('one');
    f.service.configure({historyTurnLimit:1});
    await f.reopen(); await f.service.sync();
    assert.deepEqual(f.sent.flatMap(b=>b.messages.map(m=>m.content)), Array.from({length:34},(_,i)=>'turn-'+(i+6)));
    assert.equal(f.sent.length,1);
    await f.bind('two'); await f.service.sync();
    assert.deepEqual(f.sent.filter(b=>b.space==='two').flatMap(b=>b.messages.map(m=>m.content)), ['turn-39']);
});

test('a local HTTP binding automatically uploads ordered timestamped batches over HTTP without an explicit sync', async t => {
    const f = await fixture(t), batches: {space_ids:string[];messages:{content:string;chat_time:string}[]}[] = [];
    const cloud = createServer(async (req,res) => {
        const chunks = [];
        for await (const chunk of req) chunks.push(chunk);
        const input = JSON.parse(Buffer.concat(chunks).toString());
        let data;
        switch (req.url) {
        case '/get/memory': data = {topic_detail_list:[]}; break;
        case '/add/message':
            batches.push(input);
            data = {success:true,task_id:'local-'+batches.length}; break;
        case '/get/status': data = {status:'completed',memory_views:{project:{open_episode_messages:0}}}; break;
        default: res.writeHead(404).end(); return;
        }
        res.writeHead(200,{'Content-Type':'application/json'}).end(JSON.stringify({code:0,data}));
    });
    async function listen(server: Server) {
        await new Promise<void>(resolve => server.listen(0,'127.0.0.1',resolve));
        t.after(() => new Promise<void>(resolve => server.close(() => resolve())));
        const address = server.address();
        assert.ok(address && typeof address === 'object');
        return 'http://127.0.0.1:'+address.port;
    }
    f.service.configure({baseUrl:await listen(cloud)});
    Reflect.deleteProperty(f.service.cloud,'call');
    const local = await listen(createLocalServer(f.service));
    f.service.start();
    const response = await fetch(local+'/api/projects',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({root:f.root,agentType:'codex-cli',spaceId:'fixture'})});
    assert.equal(response.status,200,await response.text());
    await t.waitFor(() => assert.equal(f.service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'done'),{timeout:10000});
    assert.deepEqual(batches.flatMap(b => b.messages.map(m=>m.chat_time)),
        [f.time(9,2),f.time(9,3),f.time(11,2),f.time(11,3),f.time(10,2),f.time(10,3)]);
    assert.ok(batches.length>1 && batches.every(b=>b.space_ids.length===1 && b.space_ids[0]==='fixture'));
});

for (const terminal of ['cancelled','expired'] as const) {
    test('a definitive rejection after the delivery was '+terminal+' clears only its uncertain outcome', async t => {
        const f = await fixture(t), bound = await f.bind('one');
        let entered!: () => void, reject!: (error: Error) => void;
        const sending = new Promise<void>(resolve => { entered = resolve; });
        const response = new Promise<never>((_,fail) => { reject = fail; });
        const original = f.service.cloud.call.bind(f.service.cloud);
        f.service.cloud.call = (endpoint,input,context) => {
            if (endpoint !== 'add/message') return original(endpoint,input,context);
            entered();
            return response;
        };
        const sync = f.service.sync();
        await sending;
        if (terminal === 'cancelled') f.service.unbind(bound.scopeId,'one');
        else {
            f.service.store.db.exec("UPDATE batch_deliveries SET enqueuedAt=0 WHERE status='sending'");
            f.service.deliveries.expire();
        }
        reject(Object.assign(new Error('HTTP 429'),{uncertain:false}));
        await sync;
        const prior = f.service.store.row('SELECT status,acceptanceUnknown FROM batch_deliveries')!;
        assert.equal(prior.status,terminal);
        assert.equal(prior.acceptanceUnknown,0);
        if (terminal === 'cancelled') {
            f.service.cloud.call = original;
            await f.bind('one'); await f.service.sync();
            assert.equal(f.service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'done');
        }
    });
}

test('rebinding during a send waits for the earlier receipt and resumes automatically after a definitive rejection', async t => {
    const f = await fixture(t);
    const original = f.service.cloud.call.bind(f.service.cloud);
    let rejectOld: ((reason: Error) => void) | undefined;
    let first = true;
    f.service.cloud.call = async (endpoint,body,context) => {
        if (endpoint === 'add/message' && first) {
            first = false;
            return new Promise((_resolve,reject) => {rejectOld = reject;});
        }
        return original(endpoint,body,context);
    };
    f.service.start();
    const bound = await f.bind('one');
    try {
        await t.waitFor(() => assert.ok(rejectOld),{timeout:5000});
        f.service.unbind(bound.scopeId,'one');
        await f.bind('one');
        // Both jobs target the same cloud destination. The old request still has no receipt.
        await new Promise(resolve => setTimeout(resolve,25));
        assert.equal(f.service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'scan');
    } finally { rejectOld?.(Object.assign(new Error('explicit rejection'),{uncertain:false})); }
    await t.waitFor(() => assert.equal(f.service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'done'),{timeout:10000});
    assert.equal(f.sent.flatMap(batch=>batch.messages).length,6);
});

test('alternating receipts from two spaces keep both session iterators and preserve per-space order', async t => {
    const f = await fixture(t), original = f.service.cloud.call.bind(f.service.cloud);
    const polled = new Set<string>();
    f.service.cloud.call = async (endpoint,body,context) => {
        if (endpoint === 'get/status') {
            const id = (body as {task_id:string}).task_id;
            if (!polled.has(id)) { polled.add(id); return {status:'running'} as any; }
        }
        return original(endpoint,body,context);
    };
    const imports = t.mock.method(f.service.history,'materializeSelected');
    await f.bind('one'); await f.bind('two');
    for (let pass=0; pass<12; pass++) {
        f.service.store.db.exec("UPDATE batch_deliveries SET nextRunAt=0 WHERE status='accepted'");
        await f.service.sync();
        if (!f.service.store.row("SELECT 1 FROM auto_history_jobs WHERE phase<>'done'")) break;
    }
    for (const space of ['one','two'])
        assert.deepEqual(f.sent.filter(batch=>batch.space===space).flatMap(b=>b.messages.map(m=>m.content.slice(0,2))),
            ['A9','A9','A1','A1','B1','B1']);
    assert.equal(imports.mock.callCount(),4);
});
