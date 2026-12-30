import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { processHook } from '../../src/adapters/_shared/hooks.ts';
import type { AgentEvent } from '../../src/adapters/types.ts';
import type { CreateIdentity } from '../../src/adapters/_shared/create-context.ts';
import { PluginService, accountSpaces, configureAgent } from '../helpers/configured-service.ts';

test('WorkBuddy creates named Spaces for native projects, native groups and directory tasks sharing one cwd', async t => {
    const home = mkdtempSync(join(tmpdir(), 'pm-workbuddy-scope-'));
    const cwd = join(home, 'shared-cwd');
    const workbuddy = join(home, '.workbuddy');
    const cache = join(workbuddy, 'storage/user-account-personal/scoped/instance');
    mkdirSync(cache, { recursive: true });
    writeFileSync(join(cache, 'conversation-list.json'), JSON.stringify({
        'projectlist:v1': [{ projectId: 'one', name: '项目甲' }, { projectId: 'two', name: '项目乙' }],
    }));
    const db = new DatabaseSync(join(workbuddy, 'workbuddy.db'));
    db.exec(`CREATE TABLE sessions(id TEXT PRIMARY KEY, cwd TEXT, user_id TEXT, transport TEXT, space_id TEXT, project_id TEXT, deleted_at INTEGER);
        CREATE TABLE spaces(id TEXT, user_id TEXT, name TEXT, primary_folder_path TEXT, create_folder_path TEXT, source_kind TEXT, status TEXT, deleted_at INTEGER, transport TEXT);`);
    for (const [id, name, kind] of [['one', '分组甲', 'user'], ['two', '分组乙', 'user'], ['dir', '工作目录', 'seed']])
        db.prepare("INSERT INTO spaces VALUES(?,'account',?,?,NULL,?,'active',-1,'local')").run(id!, name!, cwd, kind!);
    const fixtures = [
        ['project-one', 'one', 'one', '项目甲'], ['project-two', 'one', 'two', '项目乙'],
        ['group-one', 'one', null, '分组甲'], ['group-two', 'two', null, '分组乙'],
        ['directory', 'dir', null, 'shared-cwd'], ['unknown-name', 'one', 'unlisted', null],
    ] as const;
    for (const [session, group, project] of fixtures)
        db.prepare("INSERT INTO sessions VALUES(?,?,'account','local',?,?,-1)").run(session, cwd, group, project);
    configureAgent(home, 'workbuddy');
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    t.after(async () => { await service.stop(); db.close(); rmSync(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture' });
    const created = new Map<string, string>();
    const uploads = new Map<string, string>();
    const spaces = fixtures.flatMap(([, , , name], index) => name ? ['space-' + index] : []);
    accountSpaces(service, ...spaces);
    service.cloud.call = async (endpoint, input: any) => {
        if (endpoint === 'create/space') {
            const index = fixtures.findIndex(f => f[3] === input.space_name);
            assert.ok(index >= 0, input.space_name);
            assert.ok(!created.has(input.space_name), 'duplicate create');
            const id = 'space-' + index;
            created.set(input.space_name, id);
            return { space_id: id, space_name: input.space_name } as any;
        }
        if (endpoint === 'get/memory') return { topic_detail_list: [] } as any;
        if (endpoint === 'search/memory') return { content: 'matched-' + input.space_ids[0] } as any;
        if (endpoint === 'add/message') {
            assert.equal(input.space_ids.length, 1);
            uploads.set(input.space_ids[0], input.messages[0].content);
            return { success: true, task_id: 'upload-' + input.space_ids[0] } as any;
        }
        if (endpoint === 'get/status') return { status: 'completed' } as any;
        throw new Error('Unexpected cloud request ' + endpoint);
    };
    const request = Object.assign((event: AgentEvent) => service.event(event), {
        createContext: (identity: CreateIdentity) => service.createContext(identity),
    });
    const transcripts = join(workbuddy, 'projects', 'fixture');
    mkdirSync(transcripts, { recursive: true });
    for (const [nativeSessionId, , , name] of fixtures) {
        const path = join(transcripts, nativeSessionId + '.jsonl');
        const prompt = 'first prompt for ' + nativeSessionId;
        const hook = (hook_event_name: string) => processHook('workbuddy', {
            session_id: nativeSessionId, cwd, transcript_path: path, generation_id: 'first', hook_event_name, prompt,
        }, { request, env: { HOME: home } });
        const timestamp = Date.now();
        const source = { sessionId: nativeSessionId, cwd, providerData: { conversationRequestId: 'first' } };
        const user = { ...source, type: 'message', id: 'user', role: 'user', content: prompt, timestamp,
            providerData: { ...source.providerData, startsNewUserRequest: true } };
        writeFileSync(path, JSON.stringify(user) + '\n');
        const output = await hook('UserPromptSubmit');
        const scope = service.store.memory.resolve('workbuddy', cwd, true, nativeSessionId);
        assert.deepEqual(scope?.spaceIds, name ? [created.get(name)] : undefined, nativeSessionId);
        if (!name) {
            assert.doesNotMatch(JSON.stringify(output), /matched-/);
            continue;
        }
        assert.match(JSON.stringify(output), new RegExp('matched-' + created.get(name)));
        const answer = { ...source, type: 'message', id: 'answer', role: 'assistant', content: 'answer', status: 'completed', timestamp: Date.now() };
        const end = { ...source, type: 'acp-terminal-state', requestId: 'first', parentId: 'answer', stopReason: 'end_turn', timestamp: Date.now() };
        writeFileSync(path, [user, answer, end].map(record => JSON.stringify(record)).join('\n') + '\n');
        await hook('Stop');
    }
    await service.sync();
    assert.equal(created.size, 5);
    assert.deepEqual([...uploads].sort(), fixtures.flatMap(([id, , , name]) =>
        name ? [[created.get(name), 'first prompt for ' + id]] : []).sort());
    const choices = await service.projects('workbuddy');
    assert.equal(choices.length, 5);
    assert.equal(choices.filter(project => project.hostProjectId).length, 4);
    assert.equal(choices.filter(project => !project.hostProjectId && project.root === cwd).length, 1);

    const originalGroup = service.store.row("SELECT id FROM sessions WHERE nativeSessionId='group-one'");
    const groupSession = service.store.session(String(originalGroup?.id))!;
    db.prepare("UPDATE sessions SET space_id='two' WHERE id='group-one'").run();
    assert.equal(service.store.memory.forSession(groupSession), undefined);
    assert.deepEqual(service.store.memory.resolve('workbuddy', cwd, true, 'group-one')?.spaceIds, [created.get('分组乙')]);
    assert.deepEqual(service.store.memory.resolve('workbuddy', cwd, true, 'directory')?.spaceIds, [created.get('shared-cwd')]);
});
