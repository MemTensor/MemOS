import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { profiles } from '../../src/adapters/registry.ts';
import { codexProject, Store, seedLegacyBatch } from '../helpers/configured-service.ts';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { sanitizeStoredContent } from '../../src/storage/sanitize-content.ts';

for (const agent of ['pi', 'deepseek-harness', 'codex-cli']) {
    test(agent + ' keeps one trace body across restart, legacy migration and replay', t => {
        const dir = mkdtempSync(join(tmpdir(), 'pm-trace-')), path = join(dir, 'memory.sqlite');
        let store = new Store(path);
        t.after(() => { store.close(); rmSync(dir, { recursive:true, force:true }); });
        const nativeProject = agent === 'codex-cli' ? codexProject(store, dir, ['s'], 'trace') : undefined;
        store.bindProject('trace', dir, 'space', 'http://fixture', agent, '', false, nativeProject);
        const session = store.registerSession({agentType:agent, nativeSessionId:'s', cwd:dir});
        store.startTurn(session.id, 'turn');
        const time = new Date().toISOString();
        const messages = [
            {role:'user', content:'question', source:{kind:'user'}, chat_time:time},
            {role:'assistant', content:'calling', tool_calls:[{id:'c',type:'function',function:{name:'read',arguments:'{}'}}], chat_time:time},
            {role:'tool', content:[{type:'text',text:'UNIQUE_RESULT'}], tool_call_id:'c', chat_time:time},
        ];
        const records = messages.map((message,i) => ({sourceId:'event-'+i, nativeTurnId:'turn', raw:{type:'message',id:'host-'+i,message}, message}));
        const before = structuredClone(records);
        const replay = () => store.capture(session.id, records);
        const stored = () => store.rows('SELECT id,sourceId,raw,message,createdAt FROM traces ORDER BY id');
        const verify = () => {
            assert.equal(stored().length,3);
            for (const row of stored()) {
                const raw = JSON.parse(String(row.raw));
                assert.ok(!Object.hasOwn(raw,'message'));
                assert.doesNotMatch(String(row.raw),/UNIQUE_RESULT|calling|question/);
                assert.equal(JSON.parse(String(row.message)).chat_time,time);
            }
            const traces = store.sessionDetail(session.id,1,10,'turn').traces;
            for (const row of traces) {
                assert.deepEqual((row.raw as any).message,row.message);
                assert.deepEqual(normalizeTaskTrace(agent, {sourceId:String(row.sourceId),raw:row.raw,message:row.message as any})?.message,row.message);
            }
            return store.uploadTraces(session.id,traces).map(row => row.message);
        };
        assert.equal(replay(),3);
        assert.deepEqual(records,before);
        const upload = verify();
        assert.equal(upload.length,3);
        assert.match(JSON.stringify(upload),/UNIQUE_RESULT/);
        assert.equal(replay(),0);
        seedLegacyBatch(store, session.id, 'turn');
        // A legacy Codex session without round metadata may not resume pending uploads.
        store.db.exec("UPDATE batches SET uploaded=1,attempts=1,status='accepted',taskId='fixture-task'");
        const batches = store.rows('SELECT * FROM batches');
        assert.ok(batches.length);
        const original = stored();
        for (const row of original) store.db.prepare('UPDATE traces SET raw=? WHERE id=?')
            .run(JSON.stringify({...JSON.parse(String(row.raw)),message:JSON.parse(String(row.message))}),Number(row.id));
        store.db.exec('PRAGMA user_version=5');
        store.close();
        store = new Store(path);
        assert.deepEqual(verify(),upload);
        const migrated = stored();
        sanitizeStoredContent(store.db);
        assert.deepEqual(stored(),migrated);
        assert.deepEqual(store.rows('SELECT * FROM batches'),batches);
        assert.deepEqual(migrated.map(({raw,...row})=>row),original.map(({raw,...row})=>row));
    });
}

test('late native time repairs the message column and historical source evidence survives cleanup', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    store.bindProject('trace','/fixture','space','http://fixture','pi');
    const session = store.registerSession({agentType:'pi',nativeSessionId:'s',cwd:'/fixture'});
    store.startTurn(session.id,'turn');
    const time = new Date().toISOString();
    const record = {sourceId:'e',nativeTurnId:'turn',raw:{type:'message',createdAt:time},message:{role:'user',content:'question'}};
    assert.equal(store.capture(session.id,[record]),1);
    const row = () => store.row('SELECT id,raw,message FROM traces')!;
    const message = {...JSON.parse(String(row().message)),chat_time:time};
    assert.ok(store.restoreTrace(Number(row().id),{...record,message}));
    assert.deepEqual(JSON.parse(String(row().raw)),{type:'message'});
    assert.equal((store.sessionDetail(session.id).traces[0]!.raw as any).message.chat_time,time);
    const legacy = {type:'message',message:{...message,id:'original-native-id'}};
    store.db.prepare('UPDATE traces SET raw=?').run(JSON.stringify(legacy));
    sanitizeStoredContent(store.db);
    assert.deepEqual(store.sessionDetail(session.id).traces[0]!.raw,legacy);
    assert.deepEqual(JSON.parse(String(row().message)),message);
});

test('every registered agent goes through single-body SQLite storage and restores its envelope', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    for (const {agentId:agent} of profiles) {
        const cwd = '/fixture/' + agent;
        const nativeProject = agent === 'codex-cli' ? codexProject(store, cwd, ['native-'+agent], agent) : undefined;
        store.bindProject(agent,cwd,'space','http://fixture',agent, '', false, nativeProject);
        const session = store.registerSession({agentType:agent,nativeSessionId:'native-'+agent,cwd});
        store.startTurn(session.id,'t');
        // Rapid binds can advance the monotonic binding clock beyond the wall clock.
        const time = String(store.row('SELECT boundAt FROM bindings WHERE objectId=?',session.objectId)!.boundAt);
        const message = {role:'assistant',content:'one body for '+agent,chat_time:time};
        const input = {sourceId:'m',nativeTurnId:'t',raw:{type:'message',id:'source',message},message};
        assert.equal(store.capture(session.id,[input]),1,agent);
        const row = store.row('SELECT raw,message FROM traces WHERE sessionId=?',session.id)!;
        assert.ok(!Object.hasOwn(JSON.parse(String(row.raw)),'message'),agent);
        const saved = JSON.parse(String(row.message));
        assert.equal(saved.content,message.content,agent);
        assert.equal(saved.chat_time,time,agent);
        assert.deepEqual((store.sessionDetail(session.id).traces[0]!.raw as any).message,saved,agent);
        // A reread is idempotent. Equal text at the same time from another
        // source, or from the next turn, must be retained for every profile.
        const sibling = {...input,sourceId:'sibling',raw:{...input.raw,id:'sibling'}};
        assert.equal(store.capture(session.id,[input,sibling]),1,agent);
        store.startTurn(session.id,'next');
        const next = {...input,sourceId:'next',nativeTurnId:'next',raw:{...input.raw,id:'next'}};
        assert.equal(store.capture(session.id,[input,sibling,next]),1,agent);
        assert.equal(store.capture(session.id,[input,sibling,next]),0,agent);
        assert.deepEqual(store.rows(`SELECT u.nativeKey,json_extract(t.message,'$.chat_time') AS clock
            FROM traces t JOIN turns u ON u.id=t.conversationId WHERE t.sessionId=? ORDER BY t.id`,session.id)
            .map(row=>[row.nativeKey,row.clock]),[['t',time],['t',time],['next',time]],agent);
    }
});
