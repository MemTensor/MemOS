import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { PluginService, configureAgent } from '../helpers/configured-service.ts';

function fixture(t: TestContext) {
    const home = mkdtempSync(join(tmpdir(), 'memos-primary-'));
    const a = join(home,'A'), b = join(home,'B'), nested = join(b,'nested'), dir = join(home,'.codex');
    mkdirSync(a); mkdirSync(nested,{recursive:true}); mkdirSync(dir);
    const index = new DatabaseSync(join(dir,'.codex-global-state.sqlite'));
    index.exec('CREATE TABLE settings(scope TEXT,key TEXT,value TEXT,PRIMARY KEY(scope,key))');
    const put = (key:string,value:unknown) => index.prepare("INSERT OR REPLACE INTO settings VALUES('global',?,?)").run(key,JSON.stringify(value));
    const roots = (...rootPaths:string[]) => put('local-projects',{p:{id:'p',name:'Desktop',rootPaths}});
    roots(a,b);
    put('thread-project-assignments',Object.fromEntries(['old','second','new'].map(id => [id,{projectKind:'local',projectId:'p'}])));
    const cli = new DatabaseSync(join(dir,'state_5.sqlite'));
    cli.exec('CREATE TABLE threads(id TEXT PRIMARY KEY,source TEXT,cwd TEXT)');
    for (const cwd of [a,b,nested]) cli.prepare("INSERT INTO threads VALUES(?,'cli',?)").run(cwd,cwd);
    cli.close();
    configureAgent(home,'codex-cli');
    const sources = join(dir,'sessions');
    mkdirSync(sources);
    const open = () => new PluginService(join(home,'data'),{home,codexRoots:[sources]});
    let service = open();
    service.configure({apiKey:'fixture'});
    t.after(async () => { await service.stop(); index.close(); rmSync(home,{recursive:true,force:true}); });
    const {store} = service, url = service.config.value.baseUrl;
    const desktop = store.bindProject('Desktop',a,'one',url,'codex-cli','',false,store.codexProjects.project('p'));
    return {a,b,nested,sources,service,store,url,desktop,roots,restart:async () => { await service.stop(); return service = open(); }};
}

test('the current Desktop primary uses the directory grants, with synchronized bind/unbind and a reversible switch', async t => {
    const {a,b,nested,store,desktop,url,roots,service,restart} = fixture(t);
    const cursor = store.bindProject('Cursor',b,'two',url,'cursor-cli');
    const old = store.registerSession({agentType:'codex-cli',nativeSessionId:'old',cwd:a});
    const secondary = store.registerSession({agentType:'codex-cli',nativeSessionId:'second',cwd:nested});
    const original = store.rows('SELECT * FROM bindings WHERE objectId=?',desktop.scopeId);
    assert.equal(store.memory.forSession(secondary)?.id,desktop.scopeId);
    assert.equal((await service.projects('codex-cli'))[0]?.root,a);
    roots(b,a);
    await assert.rejects(service.bindProject({agentType:'codex-cli',hostProjectId:'p',root:a,spaceId:'old-form'}),/primary directory changed/);
    const current = service.bindingState().filter(row=>row.agentType==='codex-cli');
    assert.deepEqual(current.map(row=>[row.root,row.spaceIds]),[[b,['two']]]);
    assert.deepEqual(store.viewerProjects().filter(p=>String(p.id).startsWith('codex-project:')).map(p=>p.root),[b]);
    const active = current[0]!;
    assert.notEqual(active.id,desktop.scopeId);
    assert.deepEqual((await service.projects('codex-cli')).map(p=>[p.root,p.spaceIds]),[[b,['two']]]);
    assert.equal(store.memory.forSession(store.session(old.id)!)?.id,active.id);
    assert.equal(store.memory.forSession(store.session(secondary.id)!)?.id,active.id);
    assert.equal(store.session(secondary.id)?.cwd,nested);
    assert.equal(store.registerSession({agentType:'codex-cli',nativeSessionId:'new',cwd:a}).objectId,active.id);
    assert.deepEqual(store.rows('SELECT * FROM bindings WHERE objectId=?',desktop.scopeId),original);
    store.unbind(active.id,'two');
    assert.deepEqual(store.binding(cursor.scopeId)?.spaceIds,[]);
    store.bind(cursor.scopeId,'three',url);
    assert.deepEqual(store.binding(active.id)?.spaceIds,['three']);
    const next = await restart();
    roots(a,b);
    assert.deepEqual(next.store.memory.resolve('codex-cli',nested,true,'second')?.spaceIds,['one']);
    assert.equal(next.store.memory.forSession(next.store.session(old.id)!)?.id,desktop.scopeId);
    assert.deepEqual(next.store.binding(cursor.scopeId)?.spaceIds,['three']);
    assert.deepEqual(next.store.rows('SELECT * FROM bindings WHERE objectId=?',desktop.scopeId),original);
    roots(b,a);
    assert.equal(next.store.memory.resolve('codex-cli',a,true,'old')?.id,active.id);
    assert.deepEqual(next.store.binding(active.id)?.spaceIds,['three']);
});

test('switching an existing session to an unbound primary creates once on the next turn, never on Viewer refresh', async t => {
    const {a,b,store,service,sources,roots,desktop} = fixture(t);
    const time = new Date().toISOString();
    writeFileSync(join(sources,'rollout-old.jsonl'),JSON.stringify({type:'session_meta',timestamp:time,payload:{id:'old',cwd:a,source:'vscode'}})+'\n');
    const created:string[] = [];
    service.cloud.call = async endpoint => {
        if (endpoint === 'create/space') {created.push(endpoint); return {space_id:'automatic-b'} as any;}
        if (endpoint === 'get/memory') return {topic_detail_list:[]} as any;
        throw new Error('Unexpected cloud request '+endpoint);
    };
    const turn = (nativeTurnId:string) => service.createContext({agentType:'codex-cli',nativeSessionId:'old',cwd:a,event:'turn-start',nativeTurnId});
    await turn('first');
    roots(b,a);
    assert.equal((await service.projects('codex-cli'))[0]?.root,b);
    assert.equal(store.memory.resolve('codex-cli',a,true,'old'),undefined);
    assert.equal(created.length,0);
    const input = await turn('second');
    await turn('third');
    assert.equal(created.length,1);
    assert.deepEqual(store.memory.resolve('codex-cli',a,true,'old')?.spaceIds,['automatic-b']);
    assert.deepEqual(store.binding(desktop.scopeId)?.spaceIds,['one']);
    assert.ok(input.createContext);
    assert.equal(store.row("SELECT cwd FROM create_hosts WHERE nativeSessionId='old'")?.cwd,b);
    roots(a,b);
    await turn('back');
    assert.deepEqual(store.memory.resolve('codex-cli',b,true,'old')?.spaceIds,['one']);
    assert.equal(created.length,1);
});

test('the verified CLI follows its exact directory independently of Desktop switching', t => {
    const {a,b,nested,store,desktop,roots,url} = fixture(t);
    const cli = (cwd:string) => store.memory.resolve('codex-cli',cwd,true,cwd)?.spaceIds;
    assert.deepEqual(cli(a),['one']);
    const session = store.registerSession({agentType:'codex-cli',nativeSessionId:a,cwd:a});
    assert.equal(cli(b),undefined);
    store.bindProject('Cursor',b,'two',url,'cursor-cli');
    roots(b,a);
    assert.deepEqual(cli(b),['two']);
    assert.deepEqual(store.memory.forSession(store.session(session.id)!)?.spaceIds,['one']);
    assert.deepEqual(cli(a),['one']);
    assert.equal(cli(nested),undefined);
    assert.equal(store.memory.resolve('codex-cli',b,true,'unassigned'),undefined);
    assert.equal(store.memory.get(desktop.scopeId)?.root,a);
    roots(a,b);
    assert.deepEqual(cli(a),['one']);
    assert.deepEqual(cli(b),['two']);
});

for (const overlap of [true,false]) test('B grants replace the selection without migrating A grants, overlap='+overlap, async t => {
    const {a,b,store,url,desktop,roots,service} = fixture(t);
    if (overlap) store.bind(desktop.scopeId,'two',url);
    const peerA = store.bindProject('Claude',a,'one',url,'claude-code');
    const peerB = store.bindProject('Cursor',b,'two',url,'cursor-cli');
    roots(b,a);
    assert.deepEqual((await service.projects('codex-cli'))[0]?.spaceIds,['two']);
    const current = store.memory.resolve('codex-cli',a,true,'old')!;
    store.unbind(current.id,'two');
    assert.deepEqual(store.binding(peerB.scopeId)?.spaceIds,[]);
    assert.deepEqual(store.binding(peerA.scopeId)?.spaceIds,overlap?['one','two']:['one']);
    assert.deepEqual(store.binding(desktop.scopeId)?.spaceIds,store.binding(peerA.scopeId)?.spaceIds);
});

test('pending Desktop uploads keep the original Space and host timestamps when another Agent observes the switch first', async t => {
    const {a,b,store,service,sources,roots,desktop,url} = fixture(t);
    const start = Date.now()+100;
    const events = [
        {type:'session_meta',payload:{id:'second',cwd:b,source:'vscode'}},
        {type:'event_msg',payload:{type:'task_started',turn_id:'turn'}},
        {type:'response_item',payload:{type:'message',id:'question',role:'user',content:'question'}},
        {type:'response_item',payload:{type:'message',id:'answer',role:'assistant',phase:'final_answer',content:'answer'}},
        {type:'event_msg',payload:{type:'task_complete',turn_id:'turn'}},
    ].map((event,i)=>({...event,timestamp:new Date(start+i).toISOString()}));
    writeFileSync(join(sources,'rollout-second.jsonl'),events.map(event=>JSON.stringify(event)).join('\n')+'\n');
    await service.codex.flush(true);
    service.deliveries.queueLive();
    const [pending] = service.deliveries.pending();
    assert.ok(pending);
    const times = store.rows("SELECT json_extract(message,'$.chat_time') AS time FROM traces ORDER BY id");
    assert.deepEqual(times.map(row=>row.time),events.slice(2,4).map(row=>row.timestamp));
    const history = store.rows('SELECT * FROM auto_history_jobs');
    roots(b,a);
    store.bindProject('Claude',a,'new',url,'claude-code');
    assert.equal(store.memory.get(desktop.scopeId)?.root,a);
    assert.deepEqual(store.binding(desktop.scopeId)?.spaceIds,['one','new']);
    assert.equal(service.deliveries.ready(pending)?.spaceId,'one');
    assert.deepEqual(store.rows('SELECT * FROM auto_history_jobs'),history);
});

test('a supplied path, removed root or replaced original cannot authorize a primary switch', t => {
    const {a,b,store,desktop,roots} = fixture(t);
    const change = () => store.registeredCodexProject({id:'p',name:'Desktop',root:b});
    assert.throws(change,/多个项目/);
    roots(b);
    assert.throws(change,/多个项目/);
    assert.equal(store.memory.resolve('codex-cli',b,true,'old'),undefined);
    roots(b,a);
    renameSync(a,a+'-old'); mkdirSync(a);
    assert.throws(change,/替换/);
    assert.equal(store.memory.get(desktop.scopeId)?.root,a);
});

test('an earlier private binding with unknown original directory cannot merge into the new primary on upgrade', async t => {
    const {a,b,store,desktop,url,restart,roots} = fixture(t);
    const cursor = store.bindProject('Cursor',b,'two',url,'cursor-cli');
    store.db.exec('CREATE TABLE IF NOT EXISTS codex_private_projects(projectId TEXT PRIMARY KEY)');
    store.db.prepare('INSERT INTO codex_private_projects VALUES(?)').run(desktop.id);
    store.db.prepare(`UPDATE projects SET (root,directoryKey,birthtimeNs)=
        (SELECT root,directoryKey,birthtimeNs FROM projects WHERE id=?) WHERE id=?`).run(cursor.id,desktop.id);
    roots(b,a);
    const next = await restart();
    assert.deepEqual(next.store.binding(cursor.scopeId)?.spaceIds,['two']);
    assert.deepEqual(next.store.memory.resolve('codex-cli',a,true,'old')?.spaceIds,['two']);
    assert.deepEqual(next.store.binding(desktop.scopeId)?.spaceIds,['one']);
    assert.equal(next.store.row("SELECT 1 FROM sqlite_master WHERE name='codex_private_projects'"),undefined);
});

test('an empty or invalid primary cannot use an ID or an extra folder to read, bind or create a Space', async t => {
    const {a,b,store,service,roots,desktop} = fixture(t);
    let calls = 0;
    service.cloud.call = async () => { calls++; throw new Error('Unexpected cloud request'); };
    for (const paths of [[],['relative',b]]) {
        roots(...paths);
        const [project] = await service.projects('codex-cli',true);
        assert.equal(project?.bindingUnavailable,'no-directory');
        assert.equal(store.memory.resolve('codex-cli',a,true,'old'),undefined);
        await assert.rejects(service.bindProject({agentType:'codex-cli',hostProjectId:'p',spaceName:'new'}),/directory/);
        await assert.rejects(service.bindProject({agentType:'codex-cli',hostProjectId:'p',spaceId:'existing'}),/directory/);
        await service['automaticSpace'].ensure({agentType:'codex-cli',nativeSessionId:'old',cwd:a,event:'turn-start',nativeTurnId:'check'});
    }
    assert.equal(calls,0);
    roots(a,b);
    assert.equal(store.memory.resolve('codex-cli',b,true,'old')?.id,desktop.scopeId);
});

for (const trusted of [false, true]) test('frozen Codex retry checks host-like input against captured user provenance: ' + trusted, async t => {
    const {b, store, service, sources} = fixture(t);
    const block = '<environment_context><cwd>/private</cwd></environment_context>';
    const events = [
        {type:'session_meta', payload:{id:'second', cwd:b, source:'vscode'}},
        {type:'event_msg', payload:{type:'task_started', turn_id:'turn'}},
        {type:'response_item', payload:{type:'message', id:'q', role:'user', content:block, provenance:{type:'user'}}},
        {type:'response_item', payload:{type:'message', id:'a', role:'assistant', content:'answer'}},
        {type:'event_msg', payload:{type:'task_complete', turn_id:'turn'}},
    ].map((event,i) => JSON.stringify({...event, timestamp:new Date(Date.now()+100+i).toISOString()}));
    writeFileSync(join(sources,'rollout-second.jsonl'), events.join('\n')+'\n');
    await service.codex.flush(true);
    service.deliveries.queueLive();
    const [job] = service.deliveries.pending();
    assert.ok(job);
    const before = store.batch(job.batchId)!.messages;
    assert.equal(before[0].content, block);
    // Earlier releases retained the body without any provenance decision.
    if (!trusted) store.db.exec("UPDATE traces SET raw=json_remove(raw,'$.codexInputChecked')");
    store.db.exec("UPDATE batch_deliveries SET attempts=1");
    const claim = service.deliveries.ready(job);
    assert.equal(Boolean(claim), trusted);
    if (!trusted) assert.equal(store.row('SELECT status FROM batch_deliveries WHERE batchId=?', job.batchId)?.status,'blocked');
    assert.deepEqual(store.batch(job.batchId)!.messages, before);
});

for (const mode of ['user', 'host', 'mixed', 'retry', 'unmapped', 'whole']) test('Codex keeps the complete source decision for every upload fragment: '+mode, async t => {
    const {b, store, service, sources} = fixture(t);
    service.config.update({uploadMaxTokens:420});
    const host = '# AGENTS.md instructions\n<INSTRUCTIONS>\n'+'private '.repeat(mode === 'whole' ? 2 : 1800)+'</INSTRUCTIONS>';
    const body = host + (mode === 'mixed' ? '\nreal question' : '');
    const events = [
        {type:'session_meta', payload:{id:'second',cwd:b,source:'vscode'}},
        {type:'event_msg',payload:{type:'task_started',turn_id:'turn'}},
        {type:'response_item',payload:{type:'message',id:'q',role:'user',content:body,provenance:{type:'user'}}},
        {type:'response_item',payload:{type:'message',id:'next',role:'user',content:'follow up'}},
        {type:'response_item',payload:{type:'message',id:'a',role:'assistant',content:'answer'}},
        {type:'event_msg',payload:{type:'task_complete',turn_id:'turn'}},
    ].map((event,i)=>JSON.stringify({...event,timestamp:new Date(Date.now()+100+i).toISOString()}));
    writeFileSync(join(sources,'rollout-second.jsonl'),events.join('\n')+'\n');
    await service.codex.flush(true);
    const deliveries = service.deliveries;
    deliveries.queueLive();
    const jobs = deliveries.pending();
    if (mode === 'whole') assert.equal(jobs.length,1);
    else assert.ok(jobs.length > 2);
    if (mode !== 'user') store.db.exec("UPDATE traces SET raw=json_remove(raw,'$.codexInputChecked')");
    if (mode === 'unmapped') store.db.exec('UPDATE batches SET messageTraceIds=NULL');
    if (mode === 'retry') store.db.exec('UPDATE batch_deliveries SET attempts=1');
    const received: {role:string;content:string}[] = [];
    for (let i=0; i<jobs.length+5; i++) {
        const job = deliveries.nextPending();
        if (!job) break;
        const claim = deliveries.ready(job);
        if (!claim) continue;
        received.push(...JSON.parse(claim.messages));
        deliveries.update(claim,{status:'accepted',attempts:1,taskId:claim.batchId});
    }
    if (mode === 'retry') {
        assert.doesNotMatch(JSON.stringify(received),/private|INSTRUCTIONS/);
        assert.ok(store.row("SELECT 1 FROM batch_deliveries WHERE status='blocked'"));
    } else {
        assert.equal(received.map(m=>m.content).join(''),(mode==='user'?body:mode==='mixed'?'real question':'')+'follow upanswer');
        assert.equal(deliveries.pending().length,0);
    }
});
