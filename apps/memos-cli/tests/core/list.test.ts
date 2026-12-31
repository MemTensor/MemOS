import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService, configureAgent } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { run, type Request } from '../../src/cli/run.ts';

async function fixture(t: TestContext, agentType = 'qwen-code', spaces = ['space']) {
    const directory = mkdtempSync(join(tmpdir(), 'pm-list-'));
    const service = new PluginService(directory, { home: directory, codexRoots: [] });
    configureAgent(directory, agentType);
    t.mock.method(service['automaticSpace'], 'ensure', async () => {});
    service.configure({ apiKey: 'fixture-key', baseUrl: 'http://127.0.0.1:1/api/openmem/v1' });
    const projectCalls: Array<{ endpoint: string; input: Record<string, any> }> = [];
    const personalCalls: Array<{ command: string; input: Record<string, any> }> = [];
    const counts: Record<string, number> = Object.fromEntries(spaces.map(space => [space, 3]));
    let projectReply = async (_endpoint: string, input: Record<string, any>): Promise<any> => {
        if (input.topic_id) return { entry_detail_list: [{ id: input.type + '-entry' }], total: 1 };
        const total = counts[input.space_id] ?? 0;
        return { total, topic_detail_list: Array.from({ length: Math.min(input.size, Math.max(0, total - (input.page - 1) * input.size)) }, (_, i) => ({
            id: input.space_id + '-' + ((input.page - 1) * input.size + i),
        })) };
    };
    let personalReply = async (command: string, input: Record<string, any>): Promise<any> => ({
        ok: true, status: 'SUCCESS', error: null,
        data: { code: 0, data: command === 'show' ? { id: input.memory_id, space_id: spaces[0] } : { memory_detail_list: [{ id: 'personal' }] } },
    });
    t.mock.method(service.cloud, 'call', async (endpoint: string, input: Record<string, any>) => {
        projectCalls.push({ endpoint, input });
        return projectReply(endpoint, input);
    });
    t.mock.method(service.personal, 'execute', async (command: string, input: Record<string, any>) => {
        personalCalls.push({ command, input });
        return personalReply(command, input);
    });
    const scopes = spaces.map(space => service.store.bindProject('Project', directory, space, service.config.value.baseUrl, agentType).scopeId);
    const identity = { agentType, nativeSessionId: 'list-session', cwd: directory, event: 'turn-start', turnKey: 'one' };
    const { createContext: context } = await service.createContext(identity);
    projectCalls.length = 0; personalCalls.length = 0;
    const server = createLocalServer(service);
    server.listen(0, '127.0.0.1'); await once(server, 'listening');
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    t.after(async () => {
        await new Promise<void>(resolve => server.close(() => resolve()));
        await service.stop();
        rmSync(directory, { recursive: true, force: true });
    });
    const requests: Array<{ path: string; body: unknown }> = [];
    const request: Request = async <T>(path: string, body: unknown, headers?: Record<string, string>) => {
        requests.push({ path, body });
        const response = await fetch(`http://127.0.0.1:${address.port}${path}`, { method: 'POST',
            headers: { 'Content-Type': 'application/json', ...headers }, body: JSON.stringify(body) });
        return await response.json() as T;
    };
    return { service, identity, context, scopes, projectCalls, personalCalls, requests, counts, request,
        cli: (args: string[]) => run(args, request, { MEMOS_PM_BIND_CONTEXT: context }),
        post: (input: Record<string, unknown>, token = context) => request<any>('/api/personal-memory', { command: 'list', input, context: token }),
        projectReply: (reply: typeof projectReply) => { projectReply = reply; },
        personalReply: (reply: typeof personalReply) => { personalReply = reply; } };
}

function page(result: any) { return result.data?.data ?? result.data; }

for (const agentType of ['qwen-code', 'claude-code']) {
    test(`list routes ${agentType} through the shared CLI and Server to bound project topics`, async t => {
        const f = await fixture(t, agentType);
        const result = await f.cli(['list']);
        assert.equal(result.ok, true, JSON.stringify(result));
        assert.equal(page(result).total, 3);
        assert.equal(page(result).current, 1);
        assert.equal(page(result).size, 10);
        assert.equal(page(result).topic_detail_list[0].space_id, 'space');
        assert.ok(f.requests.some(call => call.path === '/api/personal-memory'));
        assert.deepEqual(f.projectCalls, [{ endpoint: 'get/memory', input: { space_id: 'space', page: 1, size: 10 } }]);
        assert.deepEqual(f.personalCalls, [], 'project listing must not become personal listing or account Space discovery');
    });
}

test('list paginates across bound Spaces without listing unbound account Spaces', async t => {
    const f = await fixture(t, 'qwen-code', ['b', 'a', 'c']);
    f.counts.a = 3; f.counts.b = 4; f.counts.c = 1;
    const result = await f.cli(['list', '--page', '2', '--size', '2']);
    assert.equal(result.ok, true, JSON.stringify(result));
    assert.deepEqual(page(result).topic_detail_list.map((topic: any) => [topic.id, topic.space_id]), [['a-2', 'a'], ['b-0', 'b']]);
    assert.equal(page(result).total, 8);
    assert.equal(page(result).pages, 4);
    assert.ok(f.projectCalls.every(call => ['a', 'b', 'c'].includes(call.input.space_id)));
    assert.deepEqual(f.personalCalls, []);
});

test('list accepts each topic category, verifies its bound Space, and forwards only category pagination', async t => {
    const f = await fixture(t);
    for (const type of ['decision', 'experience', 'timeline']) {
        const result = await f.cli(['list', '--topic-id', 'known-topic', '--type', type, '--page', '2', '--size', '3']);
        assert.equal(result.ok, true, JSON.stringify(result));
        assert.deepEqual(page(result).entry_detail_list, [{ id: type + '-entry' }]);
        assert.deepEqual(f.projectCalls.at(-1), { endpoint: 'get/memory', input: { topic_id: 'known-topic', type, page: 2, size: 3 } });
    }
    assert.deepEqual(f.personalCalls, ['decision', 'experience', 'timeline'].map(() => ({ command: 'show', input: { memory_id: 'known-topic' } })));
});

test('invalid list arguments stop at CLI parsing without requesting the local Server', async () => {
    const calls: string[] = [];
    const request: Request = async <T>(path: string) => { calls.push(path); return {} as T; };
    for (const args of [
        ['--type', 'decision'], ['--topic-id', 'topic'], ['--topic-id', 'topic', '--type', 'unknown'],
        ['--page', '0'], ['--page', '1.5'], ['--size', '51'], ['--size', 'NaN'],
        ['--topic-id', ''], ['--type', 'decision', '--type', 'experience'], ['--agent', 'qwen-code'],
    ]) {
        const result = await run(['list', ...args], request, {});
        assert.equal(result.status, 'INVALID_INPUT', args.join(' '));
    }
    assert.deepEqual(calls, []);
});

test('the list Server validates project arguments even when a caller bypasses CLI parsing', async t => {
    const f = await fixture(t);
    for (const input of [{ type: 'decision' }, { topic_id: 'topic' }, { topic_id: 'topic', type: 'unknown' },
        { topic_id: 'topic', type: ['decision'] }, { page: null }, { size: true },
        { page: 0 }, { size: 51 }, { page: 1.5 }, { space_id: 'outside' }, { include_preference: true }, { include_tool_memory: false }]) {
        const result = await f.post(input);
        assert.equal(result.status, 'INVALID_INPUT', JSON.stringify(input));
    }
    assert.deepEqual(f.projectCalls, []);
    assert.deepEqual(f.personalCalls, []);
});

test('list rejects a Topic outside current project bindings before requesting its entries', async t => {
    const f = await fixture(t);
    f.personalReply(async () => ({ ok: true, status: 'SUCCESS', error: null, data: { code: 0, data: { id: 'outside-topic', space_id: 'outside' } } }));
    const result = await f.cli(['list', '--topic-id', 'outside-topic', '--type', 'decision']);
    assert.equal(result.ok, false);
    assert.deepEqual(f.projectCalls, []);
    assert.deepEqual(f.personalCalls.map(call => call.command), ['show']);
});

test('a failed Topic lookup does not request entries or fall back to personal list', async t => {
    const f = await fixture(t);
    f.personalReply(async () => ({ ok: false, status: 'UNAVAILABLE', data: null, error: { message: 'Topic lookup unavailable' } }));
    const result = await f.cli(['list', '--topic-id', 'missing-topic', '--type', 'decision']);
    assert.equal(result.ok, false);
    assert.deepEqual(f.projectCalls, []);
    assert.deepEqual(f.personalCalls.map(call => call.command), ['show']);
});

test('unbound list preserves personal pagination while topic browsing requires project bindings', async t => {
    const f = await fixture(t, 'qwen-code', []);
    const result = await f.cli(['list', '--page', '2', '--size', '3', '--include-preference', 'true']);
    assert.equal(result.ok, true, JSON.stringify(result));
    assert.deepEqual(f.personalCalls, [{ command: 'list', input: { page: 2, size: 3, include_preference: true } }]);
    assert.deepEqual(page(result).memory_detail_list, [{ id: 'personal' }]);
    const topic = await f.cli(['list', '--topic-id', 'topic', '--type', 'decision']);
    assert.equal(topic.ok, false);
    assert.equal(f.personalCalls.length, 1);
    assert.deepEqual(f.projectCalls, []);
});

test('an independent terminal keeps personal list pagination without acquiring host identity', async t => {
    const f = await fixture(t);
    const result = await run(['list', '--page', '2', '--size', '3'], f.request, {});
    assert.equal(result.ok, true, JSON.stringify(result));
    assert.deepEqual(page(result).memory_detail_list, [{ id: 'personal' }]);
    assert.deepEqual(f.personalCalls, [{ command: 'list', input: { page: 2, size: 3 } }]);
    assert.deepEqual(f.projectCalls, []);
    assert.deepEqual(f.requests.map(call => call.path), ['/api/personal-memory']);
});

test('cloud topic pagination failures are reported without personal fallback', async t => {
    const f = await fixture(t);
    f.projectReply(async () => { throw new Error('Cloud project list unavailable'); });
    const result = await f.cli(['list']);
    assert.equal(result.ok, false);
    assert.equal(result.status, 'UNAVAILABLE');
    assert.deepEqual(f.personalCalls, []);
    assert.equal(f.projectCalls.length, 1);
});

test('an in-flight list completes its initial scope while subsequent expired identity prevents dispatch', async t => {
    const f = await fixture(t);
    f.projectReply(async () => {
        await f.service.createContext({ ...f.identity, turnKey: 'two' });
        return { total: 1, topic_detail_list: [{ id: 'old-turn' }] };
    });
    const result = await f.post({});
    assert.equal(result.ok, true, JSON.stringify(result));
    assert.deepEqual(page(result).topic_detail_list.map((topic: any) => topic.id), ['old-turn']);
    const count = f.projectCalls.length;
    assert.equal((await f.post({})).status, 'CONTEXT_MISSING');
    assert.equal(f.projectCalls.length, count);
    assert.deepEqual(f.personalCalls, []);
});

test('removing a binding during list pagination suppresses the stale project response', async t => {
    const f = await fixture(t);
    f.projectReply(async () => {
        f.service.store.unbind(f.scopes[0]!, 'space');
        return { total: 1, topic_detail_list: [{ id: 'removed-space-topic' }] };
    });
    const result = await f.post({});
    assert.equal(result.status, 'NOT_BOUND');
    assert.equal(result.data, null);
    assert.deepEqual(f.personalCalls, []);
});

test('a Topic lookup survives a turn change but stops on binding revocation', async t => {
    for (const change of ['identity', 'binding']) await t.test(change, async t => {
        const f = await fixture(t);
        f.personalReply(async () => {
            if (change === 'identity') await f.service.createContext({ ...f.identity, turnKey: 'two' });
            else f.service.store.unbind(f.scopes[0]!, 'space');
            return { ok: true, status: 'SUCCESS', error: null, data: { code: 0, data: { id: 'topic', space_id: 'space' } } };
        });
        const result = await f.cli(['list', '--topic-id', 'topic', '--type', 'decision']);
        if (change === 'binding') {
            assert.equal(result.status, 'NOT_BOUND');
            assert.equal(result.data, null);
            assert.equal(f.projectCalls.length, 0);
            return;
        }
        assert.equal(result.ok, true, JSON.stringify(result));
        assert.deepEqual(page(result).entry_detail_list, [{ id: 'decision-entry' }]);
        assert.deepEqual(f.projectCalls, [{ endpoint: 'get/memory', input: { topic_id: 'topic', type: 'decision', page: 1, size: 10 } }]);
        assert.deepEqual(f.personalCalls.map(call => call.command), ['show']);
        const subsequent = await f.cli(['list', '--topic-id', 'topic', '--type', 'decision']);
        assert.equal(subsequent.ok, false, 'a new request must validate its current identity and bindings');
        assert.equal(f.projectCalls.length, 1);
        assert.equal(f.personalCalls.length, 1);
    });
});

test('cloud configuration changes during list pagination suppress the previous connection response', async t => {
    const f = await fixture(t);
    f.projectReply(async () => {
        f.service.configure({ baseUrl: 'http://127.0.0.1:2/api/openmem/v1' });
        return { total: 1, topic_detail_list: [{ id: 'previous-connection-topic' }] };
    });
    const result = await f.post({});
    assert.equal(result.ok, false);
    assert.equal(result.data, null);
    assert.deepEqual(f.personalCalls, []);
});

test('a cross-Space list continues after turn changes but stops before reading revoked Spaces', async t => {
    for (const change of ['identity', 'binding']) await t.test(change, async t => {
        const f = await fixture(t, 'qwen-code', ['a', 'b']);
        f.projectReply(async (_endpoint, input) => {
            if (input.space_id === 'a') {
                if (change === 'identity') await f.service.createContext({ ...f.identity, turnKey: 'two' });
                else f.service.store.unbind(f.scopes[1]!, 'b');
            }
            return { total: 1, topic_detail_list: [{ id: input.space_id + '-topic' }] };
        });
        const result = await f.post({});
        if (change === 'binding') {
            assert.equal(result.status, 'NOT_BOUND');
            assert.equal(result.data, null);
            assert.equal(f.projectCalls.length, 1);
            return;
        }
        assert.equal(result.ok, true, JSON.stringify(result));
        assert.deepEqual(page(result).topic_detail_list.map((topic: any) => [topic.id, topic.space_id]), [['a-topic', 'a'], ['b-topic', 'b']]);
        assert.equal(page(result).total, 2);
        assert.deepEqual(f.projectCalls.map(call => call.input.space_id), ['a', 'b']);
        assert.deepEqual(f.personalCalls, []);
    });
});
