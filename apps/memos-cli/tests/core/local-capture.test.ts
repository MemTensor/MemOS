import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { profiles } from '../../src/adapters/registry.ts';
import type { AgentEvent, TraceInput } from '../../src/adapters/types.ts';
import { stageCapture, recoverCaptures } from '../../src/adapters/_shared/capture-inbox.ts';
import { sidebarFixture, configureAgent, PluginService, Store, accountSpaces } from '../helpers/configured-service.ts';
import { captureUploads } from '../helpers/capture-uploads.ts';

function record(role: string, time?: string, key = 'first'): TraceInput {
    const message = { id: role === 'user' ? key : key+'-answer', role, content: role+' text',
        ...(role === 'user' ? {source:{kind:'user'}} : {}), ...(time ? {chat_time:time} : {}) };
    return {sourceId:message.id,nativeTurnId:key,raw:{message},message};
}
const integrityScenarios=['missing user','missing assistant','late user','late assistant','tool only','failed','interrupted','duplicate close'];
const scenarios = ['bound','unbound','auto creation','explicit creation','creation failure','connection lost',
    'service restart','plugin upgrade','unbound mid-turn','cancel','repeated events','missing time', ...integrityScenarios];
// The cross-product exercises the shared normalized storage contract. Native parsers,
// real HTTP routing and host-specific callbacks have their own independent suites.
for (const {agentId} of profiles) test(agentId+' local capture contract', async t => {
    const home = mkdtempSync(join(tmpdir(),'local-contract-'));
    t.after(()=>rmSync(home,{recursive:true,force:true}));
    configureAgent(home,agentId);
    for (const scenario of scenarios) await t.test(scenario, () => {
        const path = join(home,scenario+'.sqlite');
        let store = new Store(path,undefined,home);
        const identity = {agentType:agentId,nativeSessionId:'native',cwd:home};
        const nativeProject = sidebarFixture(store, agentId, home, [identity.nativeSessionId], 'project');
        const bind = () => store.bindProject('project',home,'space','https://fixture.invalid',agentId, '', false, nativeProject);
        try {
            if (integrityScenarios.includes(scenario)) {
                bind();
                const session=store.registerSession(identity), turn=store.startTurn(session.id,'first');
                const stamp=new Date().toISOString(), user=record('user',stamp), answer=record('assistant',stamp);
                const missingUser=scenario.endsWith(' user');
                const failure=scenario==='failed'||scenario==='interrupted' ? scenario : undefined;
                const complete=!!failure||scenario==='duplicate close';
                const records=complete ? [user,answer] : missingUser ? [answer] : [user];
                if (scenario==='tool only') records.push({sourceId:'call',nativeTurnId:'first',raw:{},
                    message:{role:'assistant',content:'',tool_calls:[{id:'a',function:{name:'read',arguments:'{}'}}],chat_time:stamp}});
                store.capture(session.id,records);
                store.finalizeTurn(session.id,'first',stamp,failure);
                store.finalizeTurn(session.id,'first',stamp);
                const state=()=>store.row('SELECT * FROM local_turn_state WHERE conversationId=?',turn.id)!;
                assert.equal(state().revision,1);
                assert.equal(state().outcome,failure??null);
                assert.equal(state().captureStatus,complete?'complete':'incomplete');
                assert.equal(store.batches().length,scenario==='duplicate close'?1:0);
                if (scenario.startsWith('late ')) {
                    store.capture(session.id,[missingUser?user:answer]);
                    store.capture(session.id,[answer,user]);
                    store.preparePendingUploads();
                    assert.equal(state().revision,2);
                    assert.equal(state().captureStatus,'complete');
                    assert.equal(store.batches().length,1);
                    assert.deepEqual(store.batches()[0]?.messages.map(m=>m.role),['user','assistant']);
                }
                return;
            }
            if (['bound','connection lost','unbound mid-turn','service restart','plugin upgrade'].includes(scenario)) bind();
            const session = store.registerSession(identity), turn = store.startTurn(session.id,'first');
            const started = store.memory.captureStart(agentId);
            const time = new Date().toISOString(), user = record('user',time);
            const answer = record('assistant',scenario==='missing time'?undefined:time);
            if (scenario==='repeated events') store.capture(session.id,[answer]);
            store.capture(session.id,[user]);
            if (scenario.endsWith(' creation')) {
                const project = bind();
                store.creation.grantCreation(project.scopeId,'space','native','first');
                assert.ok(store.creation.granted(session.id,turn.id,'space'));
            }
            if (scenario==='unbound mid-turn') store.unbind(session.objectId,'space');
            if (scenario==='creation failure') store.setCreating(session.objectId,'https://fixture.invalid');
            if (scenario==='connection lost') store.memory.deactivate(session.objectId,time);
            if (scenario==='plugin upgrade') {
                const manifest = join(home,'.memos-project-memory','adapters',agentId+'.json');
                writeFileSync(manifest,JSON.stringify({...JSON.parse(readFileSync(manifest,'utf8')),pluginVersion:'next'}));
            }
            if (scenario==='service restart'||scenario==='plugin upgrade') {
                store.close();store = new Store(path,undefined,home);
                assert.equal(store.memory.captureStart(agentId),started);
            }
            if (scenario!=='cancel') store.capture(session.id,[answer,user,answer]);
            store.finalizeTurn(session.id,'first',time,scenario==='cancel'?'cancelled':undefined);
            const detail = store.viewerSessionDetail(session.id,1,20);
            assert.equal(detail.groups.length,1);
            const messages = detail.groups[0]!.traces.map(r=>r.message as {role:string;chat_time?:string});
            assert.deepEqual(messages.map(m=>m.role),scenario==='cancel'?['user']:['user','assistant']);
            assert.equal(messages.find(m=>m.role==='user')?.chat_time,time);
            if (scenario==='missing time') assert.equal(messages.find(m=>m.role==='assistant')?.chat_time,undefined);
            assert.equal(store.rows('SELECT * FROM turns').length,1);
            if (['unbound','creation failure','unbound mid-turn'].includes(scenario)) assert.equal(store.batches().length,0);
        } finally {store.close();}
    });
});

function fixture(t: test.TestContext) {
    const home = mkdtempSync(join(tmpdir(),'local-capture-'));
    const service = new PluginService(home,{home,codexRoots:[]});
    configureAgent(home,'qwen-code');
    service.configure({apiKey:'fixture'});
    accountSpaces(service,'created','other');
    t.after(async()=>{await service.stop();rmSync(home,{recursive:true,force:true});});
    const identity = {agentType:'qwen-code',nativeSessionId:'host',cwd:home,turnKey:'first'};
    return {home,service,identity};
}
test('capture inbox snapshot distinguishes unknown from empty and counts beyond the replay budget', async t => {
    const {service, home} = fixture(t);
    const snapshot = () => service.runtimeDiagnostics().captureInbox;
    assert.equal(snapshot(), undefined);
    await service.sync();
    assert.equal(snapshot()?.count, 0);
    const dir = join(home, 'capture-inbox'), oldest = Date.now() - 120_000;
    mkdirSync(dir, {recursive:true});
    for (let i = 0; i < 66; i++) {
        const path = join(dir, (oldest + i) + '-1-abcd.json');
        writeFileSync(path, JSON.stringify({event:{agentType:'qwenwork-cn'}}));
        const time = new Date(oldest + 60_000);
        utimesSync(path, time, time);
    }
    for (const name of ['other.json', '1-1-b.json.tmp', '1-1-c.json.disconnected']) writeFileSync(join(dir, name), '');
    await service.sync();
    assert.equal(snapshot()?.count, 66);
    assert.equal(snapshot()?.oldestAt, oldest);
    assert.ok(snapshot()!.sampledAt >= oldest);
    rmSync(dir, {recursive:true});
    assert.equal(service.runtimeHealth().captureInbox?.count, 66, 'health reads the last scan without touching disk');
    writeFileSync(dir, 'not a directory');
    await service.sync();
    assert.equal(snapshot(), undefined);
});

test('an explicit creation admits its exact user and answer to one target, including a pre-bind question',async t=>{
    const {service,identity}=fixture(t);
    t.mock.method(service['automaticSpace'],'ensure',async()=>{});
    const time = new Date().toISOString();
    const {createContext}=await service.createContext({...identity,event:'turn-start',createdAt:time});
    const first=await service.event({...identity,event:'turn-start',records:[record('user',time)]});
    assert.ok(first.sessionId);
    assert.equal(first.context,'');
    assert.equal(service.visibleSession(first.sessionId),true);
    assert.equal(service.store.batches().length,0);
    const {call,uploads}=captureUploads();
    service.cloud.call=async <T>(path:string,input:unknown)=>path==='create/space'?{space_id:'created'} as T:call<T>(path,input);
    const result=await service.create({context:createContext});
    assert.equal(result.status,'CREATED',JSON.stringify(result.error));
    assert.equal(result.data?.uploadStartsNextTurn,false);
    await service.event({...identity,event:'turn-end',records:[record('assistant',new Date().toISOString())]});
    await service.sync();
    assert.equal(uploads.length,1);
    assert.deepEqual(uploads[0]!.space_ids,['created']);
    assert.deepEqual(uploads[0]!.messages.map(m=>m.content),['user text','assistant text']);
    assert.equal(service.store.rows("SELECT 1 FROM sqlite_master WHERE name='create_turn_exclusions'").length,0);
    const scope = result.data!.scopeId;
    service.store.unbind(scope,'created');
    service.store.bind(scope,'other',service.config.value.baseUrl);
    assert.equal(service.store.creation.granted(first.sessionId,first.conversationId!,'created'),false);
    await service.sync();
    assert.equal(uploads.length,1);
});
test('an offline receipt survives restart, preserves original clocks, and never replays a search', async t=>{
    const {home,service,identity}=fixture(t);
    const time=new Date().toISOString();
    const input:AgentEvent={...identity,event:'turn-start',userInput:'SEARCH_ONLY',records:[record('user',time)]};
    await stageCapture(input,home,home);
    await stageCapture({...input,event:'turn-end',records:[record('assistant',time)]},home,home);
    const dir=join(home,'capture-inbox');
    assert.equal(readdirSync(dir).length,2);
    for (const name of readdirSync(dir)) assert.doesNotMatch(readFileSync(join(dir,name),'utf8'),/SEARCH_ONLY/);
    const errors:unknown[]=[];
    await recoverCaptures(home,home,async()=>{throw new Error('retry');},e=>errors.push(e),Date.now()+60000);
    assert.equal(errors.length,2);
    await recoverCaptures(home,home,e=>service.recoverTrace(e),e=>errors.push(e),Date.now()+60000);
    assert.deepEqual(readdirSync(dir),[]);
    assert.equal(errors.length,2);
    assert.equal(service.store.rows('SELECT * FROM turns WHERE completedAt IS NOT NULL').length,1);
    assert.equal(service.store.rows('SELECT * FROM traces').length,2);
    assert.equal(service.store.rows('SELECT * FROM recalls').length,0);
    assert.equal(service.store.batches().length,0);
});

test('automatic creation finishing after the answer drains just the original complete turn once',async t=>{
    const {service,identity}=fixture(t);
    const {call,uploads}=captureUploads();
    let notify!: () => void, release!: () => void;
    const started=new Promise<void>(resolve=>{notify=resolve;});
    const finish=new Promise<void>(resolve=>{release=resolve;});
    service.cloud.call=async <T>(path:string,input:unknown)=>{
        if (path!=='create/space') return call<T>(path,input);
        notify(); await finish;
        return {space_id:'created'} as T;
    };
    const time=new Date().toISOString();
    const creating=service.createContext({...identity,event:'turn-start',createdAt:time});
    await started;
    const first=await service.event({...identity,event:'turn-start',records:[record('user',time)]});
    await service.event({...identity,event:'turn-end',records:[record('assistant',new Date().toISOString())]});
    assert.equal(service.store.batches().length,0);
    assert.equal(service.store.viewerSessionDetail(first.sessionId,1,10).groups[0]!.uploadStatus,'waiting_space');
    release(); await creating;
    await service.sync(); await service.sync();
    assert.deepEqual(uploads.map(u=>u.messages.map(m=>m.content)),[['user text','assistant text']]);
    assert.deepEqual(uploads[0]!.space_ids,['created']);
});

test('failed automatic creation and failed recall cannot erase turns or upload private local data',async t=>{
    const {service,identity}=fixture(t);
    const calls:string[]=[];
    service.cloud.call=async path=>{calls.push(path);throw Object.assign(new Error('offline'),{uncertain:false});};
    for (const key of ['first','second']) {
        const turn={...identity,turnKey:key};
        const time=new Date().toISOString();
        await service.createContext({...turn,event:'turn-start',createdAt:time});
        const first=await service.event({...turn,event:'turn-start',userInput:'query',records:[record('user',time,key)]});
        await service.event({...turn,event:'turn-end',records:[record('assistant',undefined,key)]});
        assert.ok(first.sessionId);
        assert.equal(first.context,'');
        const group=service.store.viewerSessionDetail(first.sessionId,1,10).groups.at(-1)!;
        assert.equal(group.captureStatus,'complete');
        assert.equal(group.missingTime,true);
        assert.equal(group.uploadStatus,'waiting_space');
    }
    await service.sync();
    assert.deepEqual(calls,['create/space']);
    assert.equal(service.store.rows('SELECT * FROM traces').length,4);
    assert.equal(service.store.batches().length,0);
});

test('a replacement Space cannot inherit a turn in progress during unbind',async t=>{
    const {service,identity}=fixture(t);
    const {uploads,call}=captureUploads();
    service.cloud.call=call;
    const project=service.store.bindProject('A',identity.cwd,'created',service.config.value.baseUrl,identity.agentType);
    const time=new Date().toISOString();
    await service.event({...identity,event:'turn-start',records:[record('user',time)]});
    service.store.unbind(project.scopeId,'created');
    await service.event({...identity,event:'turn-end',records:[record('assistant',time)]});
    await service.bindProject({agentType:identity.agentType,root:identity.cwd,spaceId:'other'});
    await service.sync();
    assert.equal(service.store.rows('SELECT * FROM traces').length,2);
    assert.equal(service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'done');
    assert.deepEqual(uploads,[]);
});

test('after A is detached only never-assigned turns go to B',async t=>{
    const {service,identity}=fixture(t);
    const {uploads,call}=captureUploads();
    service.cloud.call=call;
    const store=service.store;
    const a=store.bindProject('A',identity.cwd,'created',service.config.value.baseUrl,identity.agentType);
    const session=store.registerSession(identity);
    const append=(key:string)=>{
        const time=new Date().toISOString();
        store.startTurn(session.id,key);
        store.capture(session.id,['user','assistant'].map(role=>({sourceId:key+role,nativeTurnId:key,raw:{role,content:key+role,timestamp:time}})));
        store.finalizeTurn(session.id,key,time);
    };
    append('owned');
    store.unbind(a.scopeId,'created');
    append('unassigned');
    await service.bindProject({agentType:identity.agentType,root:identity.cwd,spaceId:'other'});
    await service.sync();
    assert.deepEqual(uploads.flatMap(u=>u.messages.map(m=>m.content)),['unassigneduser','unassignedassistant']);
    assert.equal(store.row("SELECT COUNT(*) n FROM batch_deliveries WHERE spaceId='other'")?.n,1);
});

test('an offline hook without a native turn ID finishes its own prompt, never a later live prompt', async t=>{
    const {home,service,identity}=fixture(t);
    const start = Date.now(), at = (ms:number)=>new Date(start+ms).toISOString();
    const {turnKey,...host}=identity;
    const withoutKey = (role:string,ms:number)=>({...record(role,at(ms)),nativeTurnId:undefined});
    await stageCapture({...host,turnKey,event:'turn-start',raw:{createdAt:at(0)},records:[withoutKey('user',0)]},home,home);
    await stageCapture({...host,event:'turn-end',raw:{createdAt:at(1)},records:[withoutKey('assistant',1)]},home,home);
    await stageCapture({...host,event:'session-end',raw:{createdAt:at(2)}},home,home);
    const live = await service.event({...host,turnKey:'second',event:'turn-start',raw:{createdAt:at(3)},records:[record('user',at(3),'second')]});
    await recoverCaptures(home,home,e=>service.recoverTrace(e),e=>{throw e;},start+60000);
    const rows=service.store.rows(`SELECT u.nativeKey,u.completedAt,COUNT(t.id) n FROM turns u
        LEFT JOIN traces t ON t.conversationId=u.id GROUP BY u.id ORDER BY u.nativeKey`);
    assert.deepEqual(rows.map(r=>[r.nativeKey,!!r.completedAt,r.n]),[['first',true,2],['second',false,1]]);
    assert.equal(service.store.session(live.sessionId)?.currentTurnId,live.conversationId);
});

import { Bridge } from '../../src/adapters/opencode-v1/extension/bridge.ts';

for (const early of [true,false]) test('mixed offline prompt and unkeyed online stop, stop first='+early,async t=>{
    const {service,identity}=fixture(t);
    const {turnKey,...host}=identity;
    const at=Date.now(), date=(i:number)=>new Date(at+i).toISOString();
    const prompt:AgentEvent={...host,turnKey,event:'turn-start',raw:{createdAt:date(0)},records:[{...record('user',date(0)),nativeTurnId:undefined}]};
    const stop:AgentEvent={...host,event:'turn-end',raw:{createdAt:date(1)},records:[{...record('assistant',date(1)),nativeTurnId:undefined}]};
    if(early)await service.event(stop);
    await service.recoverTrace(prompt);
    if(!early)await service.event(stop);
    const turns=service.store.rows('SELECT nativeKey,completedAt FROM turns');
    assert.equal(turns.length,1);
    assert.ok(turns[0]?.completedAt);
    const session=service.store.row('SELECT id FROM sessions')!;
    const groups=service.store.viewerSessionDetail(String(session.id),1,20).groups;
    assert.equal(groups.length,1);
    assert.deepEqual(groups[0]!.traces.map(r=>(r.message as {role:string}).role),['user','assistant']);
});

test('delayed receipts without chat_time respect a closed pause at original ingress',async t=>{
    const {service,identity}=fixture(t);
    const {uploads,call}=captureUploads();service.cloud.call=call;
    service.store.bindProject('A',identity.cwd,'created',service.config.value.baseUrl,identity.agentType);
    service.configure({paused:true});
    const createdAt=new Date().toISOString();
    await new Promise(r=>setTimeout(r,10));service.configure({paused:false});
    for(const role of ['user','assistant']){
        const input=record(role);
        await service.recoverTrace({...identity,event:role==='user'?'turn-start':'turn-end',raw:{createdAt},
            records:[{...input,raw:{createdAt,message:input.message}}]});
    }
    await service.sync();
    assert.equal(uploads.length,0);
    assert.equal(service.store.rows('select * from batch_deliveries').length,0);
});

test('unbinding clears the same-turn extension cache on the next observation',async t=>{
    const {service,identity}=fixture(t);
    const scope=service.store.bindProject('A',identity.cwd,'created',service.config.value.baseUrl,identity.agentType);
    const bridge=new Bridge(identity.agentType,identity.cwd,async e=>{
        const result=await service.event(e);
        if(e.event==='turn-start')result.retrieval={status:'FOUND',content:'old recall'};
        return result;
    });
    await bridge.turn('host','first',[record('user',new Date().toISOString())]);
    assert.equal(bridge.context('host'),'old recall');
    service.store.unbind(scope.scopeId,'created');
    await bridge.dispatch('host','trace-available');
    assert.equal(bridge.historyContext('host'),'');
    assert.equal(bridge.context('host'),'');
});

test('session-start creation remembers the first actual prompt while the cloud call is pending',async t=>{
    const {service,identity}=fixture(t);
    const {uploads,call}=captureUploads();
    let release!:()=>void, entered!:()=>void;
    const waiting=new Promise<void>(r=>release=r), started=new Promise<void>(r=>entered=r);
    service.cloud.call=async <T>(path:string,input:unknown)=>{
        if(path!=='create/space')return call<T>(path,input);
        entered();await waiting;return {space_id:'created'} as T;
    };
    const init=service.createContext({...identity,turnKey:undefined,event:'session-start'});
    await started;
    const submission=service.createContext({...identity,event:'turn-start'});
    await service.event({...identity,event:'turn-start',records:[record('user')]});
    await service.event({...identity,event:'turn-end',records:[record('assistant')]});
    release();await Promise.all([init,submission]);await service.sync();
    assert.deepEqual(uploads.map(u=>u.messages.map(m=>m.content)),[['user text','assistant text']]);
});

test('a replacement and additional Space can both scan for unassigned history',async t=>{
    const {service,identity}=fixture(t);
    const scope=service.store.bindProject('A',identity.cwd,'created',service.config.value.baseUrl,identity.agentType);
    service.store.unbind(scope.scopeId,'created');
    for(const target of ['other','third']) service['automatic'].bind(scope.scopeId,target,
        ()=>service.store.bind(scope.scopeId,target,service.config.value.baseUrl));
    assert.deepEqual(service.store.rows('SELECT spaceId FROM auto_history_jobs ORDER BY id').map(row=>row.spaceId),['other','third']);
});

for (const count of [63,64]) test(`${count} missing QwenWork transcripts yield to another Agent during cooldown`,async t=>{
    const {service,home,identity}=fixture(t);
    configureAgent(home,'qwenwork-cn');
    const dir=join(home,'capture-inbox'), stamp=new Date().toISOString();
    const host={agentType:'qwenwork-cn',cwd:home,nativeSessionId:'engine',nativeTurnId:'qwenwork-cn:user:u'};
    for (let i=0;i<count;i++) {
        await stageCapture({...host,event:'turn-start',raw:{transcript_path:join(home,i+'.jsonl')}},home,home);
    }
    await stageCapture({...identity,event:'turn-start',records:[record('user',stamp)]},home,home);
    const receipts=readdirSync(dir).sort(), old=new Date(Date.now()-60_000);
    assert.equal(receipts.length,count+1);
    for (const name of receipts) utimesSync(join(dir,name),old,old);
    const commits:string[]=[], diagnostics:unknown[]=[];
    const scan=(now:number)=>recoverCaptures(home,home,async event=>{
        commits.push(event.agentType);
        return service.recoverTrace(event);
    },error=>diagnostics.push(error),now);
    await scan(Date.now());
    assert.deepEqual(commits,count===63?['qwen-code']:[]);
    await scan(Date.now()+1000);
    assert.deepEqual(commits,['qwen-code']);
    assert.equal(readdirSync(dir).length,count);
    assert.deepEqual(diagnostics.map(String),['Error: CAPTURE_NATIVE_MISSING qwenwork-cn count='+count]);

    // Only the first transcript becomes available. Retry it after the receipt's actual cooldown.
    writeFileSync(join(home,'0.jsonl'),JSON.stringify({sessionId:'engine',type:'user',uuid:'u',promptId:'u',
        timestamp:stamp,message:{role:'user',content:'late submission'}})+'\n');
    const retry=statSync(join(dir,receipts[0]!)).mtimeMs+30_000;
    await scan(retry-1);
    assert.deepEqual(commits,['qwen-code']);
    await scan(retry+1);
    await scan(retry+1000);
    assert.deepEqual(commits,['qwen-code','qwenwork-cn']);
    assert.equal(readdirSync(dir).length,count-1);
    const messages=service.store.rows('SELECT message FROM traces ORDER BY id').map(row=>JSON.parse(String(row.message)));
    assert.deepEqual(messages.map(m=>[m.content,m.chat_time]),[['user text',stamp],['late submission',stamp]]);
});

test('QwenWork native tool ownership is identical after recovery',async t=>{
    const {service,home}=fixture(t);
    configureAgent(home,'qwenwork-cn');
    const host={agentType:'qwenwork-cn',cwd:home,nativeSessionId:'host',nativeTurnId:'host########0'};
    const raw={session_id:'host',prompt_id:host.nativeTurnId,tool_call_id:'x'};
    await service.event({...host,event:'turn-start',raw,records:[]});
    const records=[
        {sourceId:'u',raw:{sessionId:'host',uuid:'u',type:'user',provenance:'real_user',message:{parts:[{text:'question'}]}}},
        {sourceId:'a',raw:{sessionId:'host',uuid:'a',parentUuid:'u',type:'assistant',message:{parts:[{functionCall:{id:'x',name:'tool',args:{}}}]}}}
    ];
    await stageCapture({...host,event:'trace-available',raw,records},home,home);
    await recoverCaptures(home,home,e=>service.recoverTrace(e),e=>{throw e;},Date.now()+60000);
    assert.deepEqual(service.store.rows("select json_extract(message,'$.role') as role from traces order by id").map(r=>r.role),['user','assistant']);
});

test('native recovery repairs Pi by source identity, skips old and incomplete turns, and preserves a stable checkpoint',async t=>{
    const {service,home}=fixture(t);
    configureAgent(home,'pi');
    const dir=join(home,'.pi/agent/sessions/project'); mkdirSync(dir,{recursive:true});
    const path=join(dir,'test.jsonl');
    const stamp=new Date().toISOString(), old='2000-01-01T00:00:00.000Z';
    const host={agentType:'pi',nativeSessionId:'pi-session',cwd:home};
    const session=service.store.registerSession(host);
    const prior=service.store.startTurn(session.id,'extension-key');
    const row=(id:string,role:string,timestamp=stamp)=>({type:'message',id,timestamp,message:{role,content:id,...(role==='assistant'?{stopReason:'stop'}:{})}});
    service.store.capture(session.id,[{sourceId:'entry:u',raw:row('u','user')}]);
    service.store.finalizeTurn(session.id,'extension-key',stamp);
    const write=(rows:unknown[])=>writeFileSync(path,[{type:'session',id:host.nativeSessionId,cwd:home,timestamp:stamp},...rows].map(row=>JSON.stringify(row)).join('\n')+'\n');
    write([row('old','user',old),row('old-a','assistant',old),row('u','user'),row('a','assistant'),
        row('next','user'),row('reply','assistant'),row('unfinished','user')]);
    await service.history.recoverNative();
    const traces=()=>service.store.rows('SELECT id,conversationId,message FROM traces ORDER BY id');
    const saved=traces();
    assert.deepEqual(saved.map(r=>JSON.parse(String(r.message)).content),['u','a','next','reply']);
    assert.ok(saved.every(r=>JSON.parse(String(r.message)).chat_time===stamp));
    assert.equal(saved[1]?.conversationId,prior.id);
    assert.equal(service.store.batches().length,0);
    assert.equal(service.store.rows('SELECT * FROM native_checkpoints').length,1);
    await service.history.recoverNative();
    write([row('u','user')]);
    await service.history.recoverNative();
    assert.deepEqual(traces(),saved);
    assert.equal(service.store.rows('SELECT * FROM recalls').length,0);
});

test('100 concurrent sessions keep the original prompt, recall, terminal answer and upload together',async t=>{
    const {service,identity}=fixture(t);
    service.store.bindProject('project',identity.cwd,'created',service.config.value.baseUrl,identity.agentType);
    const {uploads,call}=captureUploads();
    service.cloud.call=call;
    let searches=0;
    service.search=async()=>{ searches++; return {ok:true,status:'FOUND',data:{content:'matched'},error:null}; };
    const stamp=new Date().toISOString();
    await Promise.all(Array.from({length:100},async (_,i)=>{
        const key='turn-'+i, host={...identity,nativeSessionId:'session-'+i,turnKey:key};
        const prompt=record('user',stamp,key),answer=record('assistant',stamp,key);
        prompt.message!.content=key;
        answer.message!.content='answer-'+i;
        const result=await service.event({...host,event:'turn-start',records:[prompt],userInput:key});
        assert.equal(result.context,'matched');
        await service.event({...host,event:'turn-end',records:[answer]});
        await service.recoverTrace({...host,event:'turn-end',records:[answer]});
    }));
    // Manual sync processes at most 20 batches per pass.
    for(let pass=0;pass<6;pass++) await service.sync();
    assert.equal(searches,100);
    assert.equal(service.store.rows("SELECT 1 FROM local_turn_state WHERE captureStatus='complete' AND revision=1").length,100);
    assert.equal(uploads.length,100);
    assert.equal(new Set(uploads.map(u=>u.messages[0]?.content)).size,100);
    for(const {messages} of uploads) {
        assert.equal(messages.length,2);
        assert.equal(messages[1]?.content,String(messages[0]?.content).replace('turn-','answer-'));
        assert.ok(messages.every(m=>m.chat_time===stamp));
    }
});

test('an unacknowledged Copilot completion locator survives a rejected commit and cannot cross a reinstall',async t=>{
    const {service,home,identity}=fixture(t);
    configureAgent(home,'copilot-cli');
    const now=Date.now(), dir=join(home,'capture-inbox');
    await stageCapture({...identity,agentType:'copilot-cli',event:'trace-available',records:[],
        raw:{hook_event_name:'agentStop',hookInvocationId:'stop',transcriptPath:'events.jsonl'}},home,home);
    assert.equal(readdirSync(dir).length,1);
    await recoverCaptures(home,home,async e=>{assert.equal((e.raw as {hookInvocationId:string}).hookInvocationId,'stop');return false;},e=>{throw e;},now+60000);
    assert.equal(readdirSync(dir).length,1);
    writeFileSync(join(home,'.memos-project-memory/adapters/copilot-cli.json'),JSON.stringify({installed:true,installedAt:new Date(now+5000).toISOString()}));
    const errors:unknown[]=[];
    await recoverCaptures(home,home,e=>service.recoverTrace(e),e=>errors.push(e),now+120000);
    assert.match(String(errors[0]),/PREVIOUS_INSTALLATION/);
    assert.equal(service.store.rows('SELECT * FROM copilot_receipts').length,0);
    assert.ok(readdirSync(dir)[0]?.endsWith('.disconnected'));
    await recoverCaptures(home,home,e=>service.recoverTrace(e),e=>errors.push(e),now+8*86400000);
    assert.deepEqual(readdirSync(dir),[]);
});

test('a later ordinary binding cannot upload just the answer of a pre-binding prompt',async t=>{
    const {service,identity}=fixture(t);
    const {uploads,call}=captureUploads();service.cloud.call=call;
    const stamp=new Date().toISOString();
    await service.recoverTrace({...identity,event:'turn-start',raw:{createdAt:stamp},records:[record('user',stamp)]});
    await new Promise(r=>setTimeout(r,10));
    service.store.bindProject('project',identity.cwd,'created',service.config.value.baseUrl,identity.agentType);
    await service.event({...identity,event:'turn-end',records:[record('assistant',new Date().toISOString())]});
    await service.sync();
    assert.equal(uploads.length,0);
    assert.equal(service.store.rows('SELECT * FROM traces').length,2);
});
