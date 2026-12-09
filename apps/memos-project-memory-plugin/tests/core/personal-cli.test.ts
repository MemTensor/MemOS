import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { run, type Request } from '../../src/cli/run.ts';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createServer, type Server } from 'node:http';
import { fileURLToPath } from 'node:url';
import { PluginService, configureAgent } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';

function recorder() {
    const calls: Array<{ path: string; body: any }> = [];
    const request: Request = async <T>(path: string, body: unknown) => {
        calls.push({ path, body });
        return { ok: true, status: 'SUCCESS', data: { code: 0, data: {} }, error: null } as T;
    };
    return { calls, request };
}

test('standalone personal commands and old aliases use only the local server', async () => {
    for (const [args, command, input] of [
        [['search', '--query', 'literal query'], 'search', { query: 'literal query' }],
        [['get', '--page', '2', '--size', '7', '--format', 'json'], 'list', { page: 2, size: 7 }],
        [['origin', 'id/with:segments', '--detail', 'detail'], 'show', { memory_id: 'id/with:segments', detail: 'detail' }],
        [['message', '--conversation-id', 'conversation', '--limit', '8'], 'messages', { conversation_id: 'conversation', message_limit_number: 8 }],
        [['status', 'task-id'], 'status', { task_id: 'task-id' }],
        [['feedback', 'wrong scope'], 'feedback', { feedback_content: 'wrong scope' }],
        [['rerank', 'question', 'doc one', 'doc two', '--top-n', '1'], 'rerank', { query: 'question', documents: ['doc one', 'doc two'], top_n: 1 }],
        [['chat', '--query', 'question'], 'chat', { query: 'question' }],
        [['extract', 'remember this'], 'extract', { messages: [{ role: 'user', content: 'remember this' }] }],
    ] as Array<[string[], string, unknown]>) {
        const { calls, request } = recorder();
        assert.equal((await run(args, request, {})).ok, true, args.join(' '));
        assert.deepEqual(calls, [{ path: '/api/personal-memory', body: { command, input } }]);
    }
});

test('personal add accepts a supplied conversation and structured messages without host identity', async t => {
    const directory = mkdtempSync(join(tmpdir(), 'personal-cli-input-'));
    t.after(() => rmSync(directory, { recursive: true, force: true }));
    const path = join(directory, 'messages.json');
    writeFileSync(path, JSON.stringify({ messages: [{ role: 'assistant', content: 'confirmed' }], conclusions: ['decision'] }));
    const { calls, request } = recorder();
    assert.equal((await run(['add', '--input', path, '--conversation-id', 'c'], request, {})).ok, true);
    assert.deepEqual(calls, [{ path: '/api/personal-memory', body: { command: 'add', input: { conversation_id: 'c', messages: [{ role: 'assistant', content: 'confirmed' }, { role: 'user', content: 'decision' }] } } }]);
});

test('knowledge-base CLI options map to their actual cloud field names through local HTTP', async () => {
    for (const [args, command, input] of [
        [['kb', 'create', '--name', 'notes'], 'kb create', { knowledgebase_name: 'notes' }],
        [['kb', 'remove', 'kb'], 'kb remove', { knowledgebase_id: 'kb' }],
        [['kb', 'add-file', '--kb-id', 'kb', '--files', '["https://example.invalid/a",{"content":"text"}]'], 'kb add-file', { knowledgebase_id: 'kb', file: [{ content: 'https://example.invalid/a' }, { content: 'text' }] }],
        [['kb', 'get-file', '--file-ids', '["f"]'], 'kb get-file', { file_ids: ['f'] }],
        [['kb', 'list-file', '--kb-id', 'kb', '--page-size', '5'], 'kb list-file', { knowledgebase_id: 'kb', page_size: 5 }],
        [['kb', 'delete-file', '--kb-id', 'kb', '--file-ids', '["f"]'], 'kb delete-file', { knowledgebase_id: 'kb', file_ids: ['f'] }],
    ] as Array<[string[], string, unknown]>) {
        const { calls, request } = recorder();
        assert.equal((await run(args, request, {})).ok, true, args.join(' '));
        assert.deepEqual(calls, [{ path: '/api/personal-memory', body: { command, input } }]);
    }
});

test('install/config commands preserve cloud CLI keys but call local management only', async () => {
    for (const [args, command, input] of [
        [['init', '--agent', 'codex'], 'init', { agent: 'codex' }],
        [['uninstall', '--agent', 'codex'], 'uninstall', { agent: 'codex' }],
        [['config', 'show'], 'config show', {}],
        [['config', 'get', 'platform.base_url'], 'config get', { key: 'platform.base_url' }],
        [['config', 'set', 'platform.base_url', 'https://example.invalid/v1'], 'config set', { key: 'platform.base_url', value: 'https://example.invalid/v1' }],
    ] as Array<[string[], string, unknown]>) {
        const { calls, request } = recorder();
        assert.equal((await run(args, request, {})).ok, true);
        assert.deepEqual(calls, [{ path: '/api/admin', body: { command, input } }]);
    }
});

test('delete requires an explicit memory ID or explicit all flag', async () => {
    for (const [args, input] of [[['delete', 'm'], { memory_ids: ['m'] }], [['delete', '--all'], { all: true }]] as Array<[string[], unknown]>) {
        const { calls, request } = recorder();
        assert.equal((await run(args, request, {})).ok, true);
        assert.deepEqual(calls[0]?.body, { command: 'delete', input });
    }
    const { calls, request } = recorder();
    for (const args of [['delete'], ['delete', 'm', '--all'], ['delete', '--user-id', 'other']]) assert.equal((await run(args, request, {})).ok, false);
    assert.deepEqual(calls, []);
});

test('invalid CLI fields and deferred project semantics never contact the local service', async () => {
    const { calls, request } = recorder();
    for (const args of [
        ['list', '--page', '0'], ['list', '--size', 'NaN'], ['chat', 'a', '--query', 'b'],
        ['kb', 'get-file', '--file-ids', '[1]'], ['kb', 'add-file', '--kb-id', 'kb', '--files', '{}'],
        ['search', 'q', '--user-id', 'other'], ['add', 'x', '--space-id', 'unbound'],
        ['config', 'get'], ['config', 'show', 'extra'], ['init'], ['status', 'a', 'b'],
        ['list', '--topic-id', 'topic', '--type', 'decision'], ['correct', '--memory-id', 'm'],
        ['status', 'task', '--format', 'xml'],
    ]) assert.equal((await run(args, request, {})).ok, false, args.join(' '));
    assert.deepEqual(calls, []);
});

test('personal list refuses a page larger than the engineering API limit before local HTTP', async () => {
    const { calls, request } = recorder();
    assert.equal((await run(['list', '--size', '51'], request, {})).status, 'INVALID_INPUT');
    assert.equal(calls.length, 0);
    assert.equal((await run(['list', '--size', '50'], request, {})).ok, true);
    assert.equal(calls[0]!.body.input.size, 50);
});

test('existing host search routing and malformed host identities cannot fall back to personal memory', async () => {
    const { calls, request } = recorder();
    assert.equal((await run(['search', 'q'], request, { MEMOS_PM_SESSION_ID: 'session', MEMOS_PM_CONVERSATION_ID: 'turn' })).ok, true);
    assert.deepEqual(calls, [{ path: '/api/search', body: { sessionId: 'session', conversationId: 'turn', query: 'q' } }]);
    calls.length = 0;
    assert.equal((await run(['add', 'q'], request, { MEMOS_PM_BIND_SESSION: 'invalid-json' })).ok, false);
    assert.deepEqual(calls, []);
});

test('command help and output format are handled without contacting any service', async () => {
    const { calls, request } = recorder();
    for (const args of [['--help'], ['list', '--help'], ['kb', 'add-file', '--help'], ['config', 'set', '--help']]) {
        const result = await run(args, request, {});
        assert.equal(result.ok, true);
        assert.equal(result.status, 'HELP');
    }
    assert.deepEqual(calls, []);
});


test('rerank model stays fixed and chat rejects search-only filter options before HTTP', async () => {
    const { calls, request } = recorder();
    assert.equal((await run(['rerank', 'q', 'd', '--model', 'memos-reranker-0.6b'], request, {})).ok, true);
    assert.deepEqual(calls, [{ path: '/api/personal-memory', body: { command: 'rerank', input: { query: 'q', documents: ['d'] } } }]);
    calls.length = 0;
    for (const args of [
        ['rerank', 'q', 'd', '--model', 'other-model'],
        ['chat', 'q', '--filter', '{}'],
    ]) assert.equal((await run(args, request, {})).ok, false);
    assert.deepEqual(calls, []);
});

async function listen(server: Server) {
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    return `http://127.0.0.1:${address.port}`;
}

test('real CLI subprocesses send stdin and KB JSON via local server and support format/help/admin', { timeout: 15000 }, async t => {
    const directory = mkdtempSync(join(tmpdir(), 'personal-cli-http-'));
    const cloudRequests: Array<{ url: string; body: Record<string, unknown> }> = [];
    const cloud = createServer(async (req, res) => {
        let text = '';
        for await (const chunk of req) text += chunk;
        cloudRequests.push({ url: req.url!, body: JSON.parse(text || '{}') });
        res.setHeader('Content-Type', 'application/json');
        res.end(JSON.stringify({ code: 0, data: req.url === '/add/message'
            ? { success: true, task_id: 'stdin-task', status: 'running' }
            : ['/get/memory', '/search/memory'].includes(req.url!) ? { memory_detail_list: [{ id: 'personal-item', memory: 'fixture' }] }
            : { file_ids: ['file-one'] } }));
    });
    const cloudUrl = await listen(cloud);
    const service = new PluginService(directory, { home: directory, codexRoots: [] });
    configureAgent(directory, 'copilot-cli');
    t.mock.method(service['automaticSpace'], 'ensure', async () => {});
    service.configure({ baseUrl: cloudUrl, apiKey: 'fixture-key' });
    const local = createLocalServer(service);
    const localUrl = await listen(local);
    t.after(async () => {
        await Promise.all([local, cloud].map(server => new Promise<void>(resolve => server.close(() => resolve()))));
        await service.stop();
        rmSync(directory, { recursive: true, force: true });
    });
    const cli = fileURLToPath(new URL('../../src/cli/index.ts', import.meta.url));
    async function invoke(args: string[], stdin?: string, extraEnv: NodeJS.ProcessEnv = {}, expectedCode = 0) {
        const proc = spawn(process.execPath, [cli, ...args], {
            cwd: directory,
            env: { PATH: process.env.PATH, MEMOS_PM_URL: localUrl, MEMOS_PM_DATA_DIR: directory, ...extraEnv },
            stdio: ['pipe', 'pipe', 'pipe'],
        });
        let stdout = '', stderr = '';
        proc.stdout.on('data', chunk => stdout += chunk);
        proc.stderr.on('data', chunk => stderr += chunk);
        proc.stdin.end(stdin);
        const [code] = await once(proc, 'close');
        assert.equal(code, expectedCode, stderr + stdout);
        return stdout;
    }
    const add = JSON.parse(await invoke(['add', '--input', '-', '--format', 'json'], JSON.stringify({ messages: [{ role: 'user', content: 'stdin material' }] })));
    assert.equal(add.data.data.task_id, 'stdin-task');
    assert.deepEqual(cloudRequests[0], { url: '/add/message', body: { messages: [{ role: 'user', content: 'stdin material' }], user_id: 'memos-cli' } });
    const kb = JSON.parse(await invoke(['kb', 'add-file', '--kb-id', 'kb-one', '--files', '["https://example.invalid/file"]']));
    assert.deepEqual(kb.data.data.file_ids, ['file-one']);
    assert.deepEqual(cloudRequests[1], { url: '/add/knowledgebase-file', body: { knowledgebase_id: 'kb-one', file: [{ content: 'https://example.invalid/file' }] } });
    const text = await invoke(['list', '--format', 'text']);
    assert.ok(text.includes('personal-item'));
    assert.equal(JSON.parse(text).ok, undefined);
    const requestCount = cloudRequests.length;
    const help = await invoke(['kb', 'add-file', '--help']);
    assert.ok(help.includes('memos kb add-file --kb-id'));
    assert.equal(cloudRequests.length, requestCount);
    const config = JSON.parse(await invoke(['config', 'get', 'platform.base_url', '--format', 'json']));
    assert.equal(config.data.value, cloudUrl);
    assert.equal(cloudRequests.length, requestCount);
    const source = { agentType: 'copilot-cli', nativeSessionId: 'host-personal-search', nativeTurnId: 'host-turn', cwd: directory, event: 'turn-start' as const };
    await service.createContext(source);
    const hostEnv = { COPILOT_AGENT_SESSION_ID: source.nativeSessionId };
    const search = JSON.parse(await invoke(['search', 'host query', '--limit', '3', '--include-preference', 'false'], undefined, hostEnv));
    assert.equal(search.status, 'FOUND');
    const hostWrite = cloudRequests.at(-1)!;
    assert.equal(hostWrite.url, '/search/memory');
    assert.equal(hostWrite.body.memory_limit_number, 3);
    assert.equal(hostWrite.body.include_preference, false);
    assert.equal(Object.hasOwn(hostWrite.body, 'conversation_id'), false);
    assert.equal(Object.hasOwn(hostWrite.body, 'agent_id'), false);
    assert.equal(hostWrite.body.user_id, 'memos-cli');
    service.store.bindProject('fixture', directory, 'project-space', service.config.value.baseUrl, source.agentType);
    const beforeRejectedSearch = cloudRequests.length;
    const project = JSON.parse(await invoke(['search', 'host query', '--limit', '3'], undefined, hostEnv, 1));
    assert.equal(project.status, 'INVALID_QUERY');
    assert.equal(cloudRequests.length, beforeRejectedSearch);
});

test('host chat/extract/feedback carry verified context while messages preserve explicit conversation IDs', async () => {
    for (const [args, command, input] of [
        [['chat', 'q'], 'chat', { query: 'q' }],
        [['extract', 'text'], 'extract', { messages: [{ role: 'user', content: 'text' }] }],
        [['feedback', 'feedback text'], 'feedback', { feedback_content: 'feedback text' }],
    ] as Array<[string[], string, unknown]>) {
        const calls: Array<{ path: string; body: unknown }> = [];
        const request: Request = async <T>(path: string, body: unknown) => {
            calls.push({ path, body });
            return (path === '/api/bind-context' ? { context: 'verified-context' }
                : { ok: true, status: 'SUCCESS', data: {}, error: null }) as T;
        };
        assert.equal((await run(args, request, { COPILOT_AGENT_SESSION_ID: 'host-session' })).ok, true);
        assert.deepEqual(calls, [
            { path: '/api/bind-context', body: { agentType: 'copilot-cli', nativeSessionId: 'host-session' } },
            { path: '/api/personal-memory', body: { command, input, context: 'verified-context' } },
        ]);
    }
    const { calls, request } = recorder();
    assert.equal((await run(['messages', '--conversation-id', 'explicit-source'], request, { COPILOT_AGENT_SESSION_ID: 'host-session' })).ok, true);
    assert.deepEqual(calls, [{ path: '/api/personal-memory', body: { command: 'messages', input: { conversation_id: 'explicit-source' } } }]);
    calls.length = 0;
    for (const command of ['chat', 'extract', 'feedback']) assert.equal((await run([command, 'text'], request, { MEMOS_PM_BIND_SESSION: 'broken' })).status, 'CONTEXT_MISSING');
    assert.deepEqual(calls, []);
});

test('host personal search options remain on the verified search route and are not retried on project rejection', async () => {
    const calls: Array<{ path: string; body: unknown }> = [];
    let rejected = false;
    const request: Request = async <T>(path: string, body: unknown) => {
        calls.push({ path, body });
        return (path === '/api/bind-context' ? { context: 'verified-context' }
            : rejected ? { ok: false, status: 'INVALID_QUERY', data: null, error: { message: '项目暂不支持这些选项' } }
            : { ok: true, status: 'FOUND', data: { content: 'personal memory' }, error: null }) as T;
    };
    const env = { COPILOT_AGENT_SESSION_ID: 'host-session' };
    const args = ['search', 'query', '--limit', '3', '--include-preference', 'false', '--preference-limit', '2', '--knowledgebase-ids', '["kb"]', '--filter', '{"tag":"fixture"}'];
    assert.equal((await run(args, request, env)).status, 'FOUND');
    const expected = [
        { path: '/api/bind-context', body: { agentType: 'copilot-cli', nativeSessionId: 'host-session' } },
        { path: '/api/search', body: { context: 'verified-context', query: 'query', options: { memory_limit_number: 3, include_preference: false, preference_limit_number: 2, knowledgebase_ids: ['kb'], filter: { tag: 'fixture' } } } },
    ];
    assert.deepEqual(calls, expected);
    calls.length = 0; rejected = true;
    assert.equal((await run(args, request, env)).status, 'INVALID_QUERY');
    assert.deepEqual(calls, expected);
    calls.length = 0;
    for (const options of [['--limit', '0'], ['--include-preference', 'invalid'], ['--knowledgebase-ids', '[1]'], ['--limit', '2', '--memory-limit-number', '3']])
        assert.equal((await run(['search', 'q', ...options], request, env)).ok, false);
    assert.deepEqual(calls, []);
});
