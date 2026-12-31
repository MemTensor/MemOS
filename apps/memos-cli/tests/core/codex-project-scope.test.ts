import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { accountSpaces, configureAgent, PluginService } from '../helpers/configured-service.ts';

test('different Desktop primaries isolate capture, Viewer, search, and uploads even when the sessions share a cwd', async t => {
    const home = await mkdtemp(join(tmpdir(), 'memos-codex-project-'));
    const roots = join(home, '.codex/sessions'), cwd = join(home, 'repo');
    await mkdir(roots, { recursive: true });
    const db = new DatabaseSync(join(home, '.codex/.codex-global-state.sqlite'));
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [roots] });
    t.after(async () => { await service.stop(); db.close(); await rm(home, { recursive: true, force: true }); });
    db.exec('CREATE TABLE settings(scope TEXT, key TEXT, value TEXT, PRIMARY KEY(scope,key))');
    const put = (key: string, value: unknown) => db.prepare("INSERT OR REPLACE INTO settings VALUES('global',?,?)").run(key, JSON.stringify(value));
    const other = join(home,'research');
    await mkdir(cwd); await mkdir(other);
    put('local-projects', { a: {name:'Design',rootPaths:[cwd]}, b: {name:'Research',rootPaths:[other,cwd]} });
    const assign = (a = 'a') => put('thread-project-assignments', { one:{projectKind:'local',projectId:a}, two:{projectKind:'local',projectId:'b'}, outside:{projectKind:'local',projectId:'a'} });
    assign();
    put('projectless-thread-ids', ['outside']);
    configureAgent(home, 'codex-cli');
    service.configure({ apiKey:'fixture' });
    accountSpaces(service, 'space-a', 'space-b');
    await assert.rejects(service.bindProject({ agentType:'codex-cli', root:cwd, spaceId:'space-a' }), /ChatGPT project/);
    const a = await service.bindProject({ agentType:'codex-cli', hostProjectId:'a', spaceId:'space-a' });
    const b = await service.bindProject({ agentType:'codex-cli', hostProjectId:'b', spaceId:'space-b' });
    assert.notEqual(a.scopeId, b.scopeId);
    const sent: Array<{ query?: string; spaces: string[] }> = [];
    service.cloud.call = async (endpoint, input: any) => {
        if (endpoint === 'get/memory') return { topic_detail_list: [] } as any;
        if (endpoint === 'get/status') return { status:'completed' } as any;
        assert.ok(endpoint === 'search/memory' || endpoint === 'add/message');
        sent.push({ query:input.query, spaces:input.space_ids });
        return (endpoint === 'search/memory' ? { content:'match' } : { success:true, task_id:'accepted-'+sent.length }) as any;
    };
    for (const id of ['one', 'two', 'outside']) {
        const at = new Date(Date.now()+100).toISOString(), key = id+'-turn';
        const events = [
            { type:'session_meta', payload:{ id,cwd,source:'cli' } },
            { type:'event_msg', payload:{ type:'task_started', turn_id:key } },
            { type:'response_item', payload:{ type:'message', id:key+'-u', role:'user', content:id } },
            { type:'response_item', payload:{ type:'message', id:key+'-a', role:'assistant', phase:'final_answer', content:'answer '+id } },
            { type:'event_msg', payload:{ type:'task_complete', turn_id:key } },
        ];
        await writeFile(join(roots,'rollout-'+id+'.jsonl'),events.map((event,index)=>JSON.stringify({...event,timestamp:new Date(Date.parse(at)+index).toISOString()})).join('\n')+'\n');
    }
    await service.codex.flush(true);
    const index = await service.sessionIndex();
    const sessions = new Map(index.sessions.map(s=>[s.nativeSessionId,s]));
    assert.equal(sessions.get('one')?.projectId, a.id);
    assert.equal(sessions.get('two')?.projectId, b.id);
    assert.equal(sessions.get('outside')?.projectId, null);
    const batches = service.store.batches();
    assert.deepEqual(batches.find(batch=>batch.sessionId === sessions.get('one')?.id)?.spaceIds, ['space-a']);
    assert.deepEqual(batches.find(batch=>batch.sessionId === sessions.get('two')?.id)?.spaceIds, ['space-b']);
    assert.ok(!batches.some(batch=>batch.sessionId === sessions.get('outside')?.id));
    const cutoff = new Date(Date.now()+60_000).toISOString();
    const history = await service['history'].selectTurns(a.scopeId, new Date(Date.now()-60_000).toISOString(), cutoff, 10);
    assert.deepEqual([...new Set(history.turns.map(turn=>turn.sessionId))], ['one']);
    for (let i = 0; i < 4; i++) await service.sync();
    assert.deepEqual(sent.filter(call=>!call.query).flatMap(call=>call.spaces).sort(), ['space-a', 'space-b']);
    const one = service.store.session(String(sessions.get('one')?.id))!;
    const turn = service.store.startTurn(one.id, 'search-fixture');
    assert.equal((await service.search({ query:'project search', sessionId:one.id, conversationId:turn.id })).ok, true);
    assert.deepEqual(sent.at(-1)?.spaces, ['space-a']);
    assign('b');
    assert.equal(service.store.memory.forSession(one), undefined);
    const moved = await service.sessionIndex();
    assert.equal(moved.sessions.find(s=>s.nativeSessionId==='one')?.projectId, b.id);
    assert.equal((await service.search({ query:'after move', sessionId:one.id, conversationId:turn.id })).ok, true);
    assert.deepEqual(sent.at(-1)?.spaces, ['space-b']);
});
