import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, renameSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Store, codexProject } from '../helpers/configured-service.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { captureTurn } from '../../src/storage/turn-capture.ts';
import { HistoryService } from '../../src/server/history.ts';

function fixture(t: TestContext) {
    const home = mkdtempSync(join(tmpdir(), 'memos-targets-'));
    const root = join(home,'app'), moved = join(home,'renamed'), path = join(home,'db.sqlite');
    mkdirSync(root);
    const store = new Store(path,undefined,home), deliveries = new Deliveries(store);
    t.after(() => { store.close(); rmSync(home,{recursive:true,force:true}); });
    const host = { agentType:'pi', cwd:root, nativeSessionId:'first' };
    const bind = (space:string, cwd=root) => store.bindProject('demo',cwd,space,'http://fixture',host.agentType);
    const a = bind('A');
    const session = store.registerSession(host);
    const append = (key:string) => {
        const turn = store.startTurn(session.id,key);
        const time = new Date(Date.now()+500).toISOString();
        const records = ['user','assistant'].map(role => ({
            sourceId:key+role, nativeTurnId:key, raw:{role,content:'secret body '+key,timestamp:time},
            message:{role,content:'secret body '+key,chat_time:time}
        }));
        store.capture(session.id,records);
        store.finalizeTurn(session.id,key,time);
        return {id:String(turn.id),records:records.map(r=>({nativeSessionId:host.nativeSessionId,sourceId:r.sourceId}))};
    };
    return { store,deliveries,home,root,moved,session,bind,a,append,host };
}

test('one native session routes new turns by cwd and keeps earlier deliveries across switches', t=>{
    const {store,deliveries,host,session,bind,moved,root,a}=fixture(t);
    mkdirSync(moved);
    const b=bind('B',moved);
    const time=new Date(Date.now()+500).toISOString();
    const send=(key:string,cwd:string,role:string)=>captureTurn(store,{...host,cwd,turnKey:key,
        event:role==='user'?'turn-start':'turn-end',records:[{sourceId:key+role,nativeTurnId:key,
            raw:{role,content:key+role,timestamp:time}}]},true);
    send('first',root,'user'); send('first',root,'assistant');
    deliveries.queueLive();
    send('overlap',root,'user');
    send('second',moved,'user'); send('second',moved,'assistant');
    send('overlap',root,'assistant');
    deliveries.queueLive();
    assert.equal(store.session(session.id)?.objectId,b.scopeId);
    assert.equal(store.session(session.id)?.cwd,moved);
    assert.equal(store.row('SELECT count(*) n FROM sessions')!.n,1);
    const routes=()=>deliveries.pending().map(row=>[JSON.parse(row.messages)[0].content,deliveries.ready(row)?.spaceId]).sort();
    assert.deepEqual(routes(),[['firstuser','A'],['overlapuser','A'],['seconduser','B']]);
    send('back',root,'user'); send('back',root,'assistant');
    deliveries.queueLive();
    assert.equal(store.session(session.id)?.objectId,a.scopeId);
    assert.deepEqual(routes(),[['backuser','A'],['firstuser','A'],['overlapuser','A'],['seconduser','B']]);
});

test('a terminal-only replay uses its own cwd without switching the active host',t=>{
    const {store,host,session,bind,moved,deliveries,a}=fixture(t);
    mkdirSync(moved);
    bind('B',moved);
    const active=store.startTurn(session.id,'current');
    const time=new Date(Date.now()+500).toISOString();
    captureTurn(store,{...host,cwd:moved,turnKey:'offline',event:'turn-end',
        records:['user','assistant'].map(role=>({sourceId:role,nativeTurnId:'offline',raw:{role,content:role,timestamp:time}}))},false);
    deliveries.queueLive();
    assert.equal(store.session(session.id)?.objectId,a.scopeId);
    assert.equal(store.session(session.id)?.currentTurnId,active.id);
    assert.deepEqual(deliveries.pending().map(row=>deliveries.ready(row)?.spaceId),['B']);
});

test('split batches retain authorization and review visibility after a directory switch and restart',t=>{
    const {store,home,host,session,bind,moved,deliveries}=fixture(t);
    Object.defineProperty(store,'uploadMaxTokens',{value:800});
    const key='split-old', time=new Date(Date.now()+500).toISOString();
    store.startTurn(session.id,key);
    store.capture(session.id,['user','assistant'].map(role=>({sourceId:role,nativeTurnId:key,
        raw:{role,content:'分片'.repeat(1200),timestamp:time}})));
    store.finalizeTurn(session.id,key,time);
    deliveries.queueLive();
    const [first,...parts]=deliveries.pending();
    assert.ok(first && parts.length>1);
    deliveries.update(first,{status:'sending',attempts:1});
    deliveries.update(first,{status:'blocked'});
    mkdirSync(moved);
    bind('B',moved);
    store.registerSession({...host,cwd:moved});
    const db=new Store(join(home,'db.sqlite'),undefined,home);
    try {
        const queue=new Deliveries(db);
        t.mock.method(db,'connectionId',()=>String(first.connectionId));
        assert.equal(queue.reviews().items[0]?.batchId,first.batchId);
        assert.equal(queue.pending().length,parts.length);
        for (const part of queue.pending()) assert.equal(queue.ready(part)?.spaceId,'A');
    } finally {db.close();}
});

test('a verified Codex CLI directory change keeps queued batches under the old binding',t=>{
    const {store,root,moved,deliveries}=fixture(t);
    mkdirSync(moved);
    for (const [space,cwd] of [['D1',root],['D2',moved]] as const) {
        const project=codexProject(store,cwd,['desktop-'+space],space,space);
        store.bindProject(space,cwd,space,'http://fixture','codex-cli','',false,project);
    }
    let cwd=root;
    store.codexProjects.cliRoot=id=>id==='cli'?cwd:undefined;
    for (const [key,path] of [['old',root],['new',moved]] as const) {
        cwd=path;
        const session=store.registerSession({agentType:'codex-cli',nativeSessionId:'cli',cwd});
        const time=new Date(Date.now()+500).toISOString();
        assert.equal(session.cwd,cwd);
        store.startTurn(session.id,key);
        store.capture(session.id,['user','assistant'].map(role=>({sourceId:key+role,nativeTurnId:key,
            raw:{role,content:key+role,timestamp:time}})));
        store.finalizeTurn(session.id,key,time);
        deliveries.queueLive();
    }
    assert.deepEqual(deliveries.pending().map(row=>[JSON.parse(row.messages)[0].content,deliveries.ready(row)?.spaceId]).sort(),
        [['newuser','D2'],['olduser','A'],['olduser','D1']]);
});

test('history from an unbound directory stays with that directory after the session moves',async t=>{
    const {store,host,home,deliveries,bind,append,session,a,moved}=fixture(t);
    store.unbind(a.scopeId,'A');
    const old=append('unassigned');
    mkdirSync(moved);
    const b=bind('B',moved);
    store.registerSession({...host,cwd:moved});
    const cutoff=new Date(Date.now()+2000).toISOString();
    const select=new HistoryService(store,{home});
    t.after(()=>select.close());
    bind('A');
    store.db.prepare('UPDATE bindings SET boundAt=?').run(cutoff);
    const history=(scope:string,space:string)=>select.selectTurns(scope,'2000-01-01T00:00:00.000Z',cutoff,10,undefined,space);
    assert.deepEqual((await history(b.scopeId,'B')).turns,[]);
    assert.deepEqual([...deliveries.sessionHistoryBatches(b.scopeId,'B',host.nativeSessionId,old.records)],[]);
    const selected=(await history(a.scopeId,'A')).turns;
    assert.deepEqual(selected.map(turn=>turn.localId),[old.id]);
    const {records}=await select.materializeSelected(a.scopeId,selected,cutoff);
    assert.equal(records.length,2);
    assert.equal([...deliveries.sessionHistoryBatches(a.scopeId,'A',host.nativeSessionId,records)].length,1);
    assert.equal(store.session(session.id)?.objectId,b.scopeId);
    assert.equal(deliveries.ready(deliveries.nextPending()!)?.spaceId,'A');
    store.unbind(a.scopeId,'A');
    assert.equal(deliveries.nextPending(),undefined);
});

test('unbind protects every overlapping prompt, including offline capture',t=>{
    const {store,session,a,bind,deliveries,host}=fixture(t);
    const time = new Date(Date.now()+10).toISOString();
    const keys=['earlier','current','offline'];
    const record=(key:string,role:string)=>({sourceId:key+role,nativeTurnId:key,raw:{role,content:key+role,timestamp:time}});
    for (const key of keys) {
        store.startTurn(session.id,key,key!=='offline');
        store.capture(session.id,[record(key,'user')]);
    }
    store.unbind(a.scopeId,'A');
    for (const key of keys) {
        store.capture(session.id,[record(key,'assistant')]);
        store.finalizeTurn(session.id,key,time);
    }
    bind('B');
    store.db.prepare('UPDATE bindings SET boundAt=?').run(new Date(Date.now()+2000).toISOString());
    const records=keys.flatMap(key=>['user','assistant'].map(role=>({nativeSessionId:host.nativeSessionId,sourceId:key+role})));
    assert.deepEqual([...deliveries.sessionHistoryBatches(a.scopeId,'B',host.nativeSessionId,records)].filter(id=>typeof id==='string'),[]);
    assert.equal(store.row("SELECT count(*) n FROM local_turn_state WHERE json_extract(uploadTargets,'$[0].spaceId')='A'")?.n,3);
});

test('the history writer cannot reassign queued or accepted turns through its default entry point',t=>{
    const {store,deliveries,host,bind,append,a}=fixture(t);
    const old=append('owned');
    deliveries.queueLive();
    bind('B');
    store.db.prepare("UPDATE bindings SET boundAt=? WHERE spaceId='B'").run(new Date(Date.now()+2000).toISOString());
    const replay=()=>[...deliveries.sessionHistoryBatches(a.scopeId,'B',host.nativeSessionId,old.records)];
    assert.deepEqual(replay(),[]);
    deliveries.update(deliveries.nextPending()!,{status:'accepted'});
    assert.deepEqual(replay(),[]);
});

test('directory rediscovery and path reuse cannot redirect frozen work or another project’s history',async t=>{
    const {store,deliveries,root,moved,session,bind,a,append,home} = fixture(t);
    const turn=append('old');
    deliveries.queueLive();
    const row = deliveries.nextPending()!;
    assert.equal(row.spaceId,'A');
    renameSync(root,moved);
    assert.equal(deliveries.ready(row)?.spaceId,'A');
    assert.equal(store.projectForDirectory(moved)?.id,a.id);
    mkdirSync(root);
    const b=bind('B');
    assert.notEqual(a.id,b.id);
    assert.equal(store.session(session.id)?.objectId,a.scopeId);
    assert.equal(store.batchForTurn(turn.id)?.objectId,a.scopeId);
    assert.equal(deliveries.ready(row)?.spaceId,'A');
    const selected=await new HistoryService(store,{home}).selectTurns(b.scopeId,'2000-01-01T00:00:00Z','2100-01-01T00:00:00Z',10);
    assert.deepEqual(selected.turns,[]);
});

test('a deferred turn keeps its destination before fan-out, later turns use both targets',t=>{
    const {store,deliveries,bind,a,append,host}=fixture(t);
    store.admitsSnapshot=()=>false;
    const old=append('old');
    assert.equal(store.batchForTurn(old.id)?.status,'deferred');
    bind('B');
    store.db.prepare("UPDATE bindings SET boundAt=? WHERE spaceId='B'").run(new Date(Date.now()+800).toISOString());
    assert.deepEqual([...deliveries.sessionHistoryBatches(a.scopeId,'B',host.nativeSessionId,old.records)],[]);
    store.admitsSnapshot=()=>true;
    deliveries.queueLive();
    assert.deepEqual(deliveries.pending().map(d=>d.spaceId),['A']);
    store.db.prepare("UPDATE bindings SET boundAt=? WHERE spaceId='B'").run(new Date().toISOString());
    append('fresh');
    deliveries.queueLive();
    assert.deepEqual(deliveries.pending().map(d=>d.spaceId).sort(),['A','A','B']);
});

test('an unassigned historical turn is claimed once, including after unbind and restart',t=>{
    const {store,home,host,session,deliveries,a,bind,append}=fixture(t);
    store.unbind(a.scopeId,'A');
    const item=append('unassigned');
    bind('B');bind('C');
    store.db.prepare("UPDATE bindings SET boundAt=?").run(new Date(Date.now()+2000).toISOString());
    const queue=(d:Deliveries,id:string)=>[...d.sessionHistoryBatches(a.scopeId,id,host.nativeSessionId,item.records)];
    assert.equal(queue(deliveries,'B').length,1);
    assert.deepEqual(queue(deliveries,'C'),[]);
    store.unbind(a.scopeId,'B');
    const other=new Store(join(home,'db.sqlite'),undefined,home);
    try {
        assert.deepEqual(queue(new Deliveries(other),'C'),[]);
        assert.equal(other.session(session.id)?.objectId,a.scopeId);
    } finally { other.close(); }
});

test('logs distinguish an unbound session from an inaccessible directory without persisting message bodies',t=>{
    const {store,a,host,root,moved,append,session}=fixture(t);
    store.unbind(a.scopeId,'A');
    append('unbound');
    store.bind(a.scopeId,'A','http://fixture');
    renameSync(root,moved);
    append('missing');
    const logs=store.rows('SELECT message FROM diagnostics').map(r=>String(r.message)).filter(m=>m.includes('upload_target'));
    const messages=logs.map(m=>JSON.parse(m));
    assert.ok(messages.some(m=>m.reason==='space_unbound' && m.cwd===root && m.sessionId===session.id && !m.spaceIds.length));
    assert.ok(messages.some(m=>m.reason==='directory-unavailable' && m.spaceIds.includes('A') && m.agentType===host.agentType));
    assert.ok(!logs.join('').includes('secret body'));
});

test('a host that opened before capture follows a proven directory move',t=>{
    const {store,host,root,moved}=fixture(t);
    const context={...host,nativeSessionId:'only-context',event:'turn-start'};
    store.creation.observe({...context,turnKey:'1'});
    renameSync(root,moved);
    const {createContext}=store.creation.observe({...context,cwd:moved,turnKey:'2'});
    assert.equal(store.creation.get(createContext)?.cwd,moved);
});

test('a CLI trace is independent of Desktop binding, release and folder rename',t=>{
    const {store,root,moved}=fixture(t);
    const native=codexProject(store,root,['desktop']);
    let cwd=root;
    store.codexProjects.cliRoot=id=>id==='cli'?cwd:undefined;
    const evt={agentType:'codex-cli',nativeSessionId:'cli',cwd};
    const session=store.registerSession(evt);
    const trace=()=>store.row('SELECT projectId FROM tasks WHERE id=?',session.taskId)?.projectId;
    const id=trace();
    assert.ok(id);
    const owner=store.bindProject('Desk',root,'D','http://fixture','codex-cli','',false,native);
    assert.equal(store.session(session.id)?.objectId,owner.scopeId);
    store.registerSession(evt);
    assert.equal(trace(),id);
    assert.notEqual(id,owner.id);
    renameSync(root,moved);
    cwd=moved;
    store.registerSession({...evt,cwd});
    assert.equal(store.memory.forSession(store.session(session.id)!)?.id,owner.scopeId);
    store.unbind(owner.scopeId,'D');
    store.registerSession({...evt,cwd});
    assert.equal(trace(),id);
    assert.deepEqual(store.memory.forSession(store.session(session.id)!)?.spaceIds,['A']);
    store.unbind(owner.scopeId,'A');
    assert.equal(store.memory.forSession(store.session(session.id)!),undefined);
});

test('a temporarily missing directory resumes the reserved Space after discovery without adding a newer Space',t=>{
    const {store,root,moved,append,bind,deliveries}=fixture(t);
    renameSync(root,moved);
    const item=append('waiting');
    deliveries.queueLive();
    assert.equal(store.batchForTurn(item.id),undefined);
    assert.equal(deliveries.nextPending(),undefined);
    store.projectForDirectory(moved);
    bind('B',moved);
    deliveries.queueLive();
    deliveries.queueLive();
    assert.deepEqual(deliveries.pending().map(row=>row.spaceId),['A']);
});

test('late records follow the original split deliveries once, even after a second Space is bound',t=>{
    const {store,session,bind,deliveries}=fixture(t);
    Object.defineProperty(store,'uploadMaxTokens',{value:800});
    const key='split';
    const turn=store.startTurn(session.id,key);
    const time = new Date(Date.now()+1000).toISOString();
    store.capture(session.id,['user','assistant'].map(role=>({sourceId:role,nativeTurnId:key,
        raw:{role,content:'分片'.repeat(1200),timestamp:time}})));
    store.finalizeTurn(session.id,key,time);
    deliveries.queueLive();
    const first=deliveries.pending();
    assert.ok(first.length>1);
    for (const part of first) deliveries.update(part,{status:'accepted',attempts:1,taskId:'ok'});
    bind('B');
    store.capture(session.id,[{sourceId:'late',nativeTurnId:key,raw:{role:'assistant',content:'late',timestamp:time}}]);
    deliveries.queueLive(); deliveries.queueLive();
    assert.deepEqual(deliveries.pending().map(row=>[row.spaceId,JSON.parse(row.messages).map((m:{content:string})=>m.content)]),[['A',['late']]]);
    assert.equal(store.batchForTurn(String(turn.id))?.sessionId,session.id);
});

test('a reserved turn survives age-based maintenance until its final destination is accepted',t=>{
    const {store,bind,deliveries,append}=fixture(t);
    bind('B');
    append('old');
    deliveries.queueLive();
    const [a,b]=deliveries.pending();
    assert.ok(a && b);
    deliveries.update(a,{status:'accepted',attempts:1,taskId:'a'});
    store.db.exec("UPDATE traces SET createdAt='2000-01-01'; UPDATE batch_deliveries SET enqueuedAt=0");
    deliveries.expire();
    assert.equal(store.expireLiveTraces(deliveries),0);
    assert.equal(deliveries.ready(b)?.spaceId,b.spaceId);
    deliveries.update(b,{status:'accepted',attempts:1,taskId:'b'});
    assert.equal(store.expireLiveTraces(deliveries),2);
});

test('an upgrade reconstructs ownership from existing batches exactly once',t=>{
    const {store,home,deliveries,append,a,host}=fixture(t);
    const item=append('legacy');
    deliveries.queueLive();
    deliveries.update(deliveries.nextPending()!,{status:'accepted',attempts:1,taskId:'original'});
    store.db.exec('UPDATE local_turn_state SET uploadTargets=NULL; ALTER TABLE local_turn_state RENAME COLUMN uploadTargets TO pendingTargets');
    const upgraded=new Store(join(home,'db.sqlite'),undefined,home);
    try {
        const queue=new Deliveries(upgraded);
        upgraded.bind(a.scopeId,'B','http://fixture');
        upgraded.db.prepare("UPDATE bindings SET boundAt=? WHERE spaceId='B'").run(new Date(Date.now()+2000).toISOString());
        assert.deepEqual([...queue.sessionHistoryBatches(a.scopeId,'B',host.nativeSessionId,item.records)],[]);
        assert.equal(upgraded.row("SELECT json_extract(uploadTargets,'$[0].spaceId') AS target FROM local_turn_state WHERE conversationId=?",item.id)?.target,'A');
        assert.deepEqual(upgraded.rows('PRAGMA foreign_key_check'),[]);
    } finally { upgraded.close(); }
});

test('a newer owned turn never uses up the history limit for an older unassigned turn', async t=>{
    const {store,home,a,append,bind}=fixture(t);
    store.unbind(a.scopeId,'A');
    const unassigned=append('unassigned');
    bind('A');
    const assigned=append('assigned');
    store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(new Date(Date.now()+1500).toISOString(),assigned.id);
    bind('B');
    const history=new HistoryService(store,{home});
    try {
        const selection=await history.selectTurns(a.scopeId,'2000-01-01T00:00:00.000Z','2100-01-01T00:00:00.000Z',1,undefined,'B');
        assert.deepEqual(selection.turns.map(item=>item.localId),[unassigned.id]);
    } finally { history.close(); }
});

test('a terminal hook in the rename gap retains the original host time and resumes after discovery',t=>{
    const {store,host,root,moved,deliveries}=fixture(t);
    const time=new Date(Date.now()+500).toISOString();
    const record=(role:string)=>({sourceId:role,nativeTurnId:'hook',raw:{role,content:role,timestamp:time}});
    captureTurn(store,{...host,event:'turn-start',turnKey:'hook',records:[record('user')]},true);
    renameSync(root,moved);
    captureTurn(store,{...host,event:'turn-end',turnKey:'hook',records:[record('assistant')]},true);
    deliveries.queueLive();
    assert.equal(deliveries.pending().length,0);
    store.projectForDirectory(moved);
    deliveries.queueLive();
    const target=deliveries.nextPending()!;
    assert.equal(target?.spaceId,'A');
    assert.deepEqual(JSON.parse(target.messages).map((m:{chat_time:string})=>m.chat_time),[time,time]);
});
