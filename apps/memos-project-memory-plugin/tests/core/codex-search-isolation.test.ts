import assert from 'node:assert/strict';
import { once } from 'node:events';
import { appendFile, mkdir, mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import type { CloudBudget, CloudContext } from '../../src/cloud/client.ts';
import { createServer } from 'node:http';
import { SearchIdentity } from '../../src/server/search-identity.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { accountSpaces, codexProject, configureAgent, PluginService } from '../helpers/configured-service.ts';

const register = '/api/codex-shell-call', redeem = '/api/codex-shell-context';
const ticket = (callId: string, turnId = 'one') => ({
    sessionId: 'thread', turnId, callId, args: ['search', 'needle', '--format', 'json']
});

async function fixture(t: test.TestContext, bound = true) {
    const home = await mkdtemp(join(tmpdir(), 'memos-search-isolation-')), roots = join(home, 'rollouts');
    await mkdir(roots);
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [roots] });
    const server = createLocalServer(service);
    t.after(async () => {
        server.closeAllConnections();
        await new Promise<void>(resolve => server.close(() => resolve()));
        await service.stop();
        await rm(home, { recursive: true, force: true });
    });
    service.configure({ apiKey: 'fixture', baseUrl: 'http://127.0.0.1:1/api' });
    accountSpaces(service, 'project-space');
    const native = codexProject(service.store, home, ['thread']);
    if (bound) service.store.bindProject(native.name, home, 'project-space', service.config.value.baseUrl, 'codex-cli', '', false, native);
    else configureAgent(home, 'codex-cli');
    const appendTurn = async (id: string, previous?: string) => {
        let time = Date.now() + 100;
        const events = [
            previous ? { type: 'event_msg', payload: { type: 'task_complete', turn_id: previous } }
                : { type: 'session_meta', payload: { id: 'thread', cwd: home, source: 'cli' } },
            { type: 'event_msg', payload: { type: 'task_started', turn_id: id, root_turn_id: id } },
            { type: 'response_item', payload: { type: 'message', role: 'user', id: 'user-' + id, content: id } }
        ];
        await appendFile(join(roots, 'rollout-thread.jsonl'),
            events.map(event => JSON.stringify({ ...event, timestamp: new Date(time++).toISOString() })).join('\n') + '\n');
    };
    await appendTurn('one');
    await service.codex.flush(true);
    const identity = { agentType: 'codex-cli', nativeSessionId: 'thread', nativeTurnId: 'one' };
    const { createContext } = await service.createContext({ ...identity, event: 'turn-start', cwd: home });
    assert.ok(createContext);
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    const url = 'http://127.0.0.1:' + address.port;
    async function post(path: string, body: unknown, deadline = Date.now() + 3000, status = 200) {
        const response = await fetch(url + path, {
            method: 'POST', body: JSON.stringify(body), signal: AbortSignal.timeout(6500),
            headers: { 'Content-Type': 'application/json', 'x-memos-deadline-at': String(deadline) }
        });
        const result = await response.json() as any;
        assert.equal(response.status, status, path + ' ' + JSON.stringify(result));
        return result;
    }
    return { service, post, appendTurn, identity };
}

test('Codex search keeps shell identity isolated through redemption, binding, a fresh turn and a slow cloud response', async t => {
    const { service, post, appendTurn } = await fixture(t);
    const shared = t.mock.method(service.codex, 'toolTurn');
    const directory = t.mock.method(service.codex, 'sessionDirectory');
    const sent: unknown[] = [];
    let finishAfter = 0;
    service.cloud.call = async <T>(endpoint: string, body: unknown) => {
        assert.equal(endpoint, 'search/memory');
        sent.push((body as { space_ids: string[] }).space_ids);
        if (finishAfter) await delay(Math.max(1, finishAfter - Date.now() + 50));
        return { content: 'hit' } as T;
    };
    const first = ticket('first');
    assert.equal((await post(register, first)).registered, true);
    assert.equal((await post(redeem, { ...first, args: ['search', 'changed'] })).context, '');
    const receipt = await post(redeem, first);
    assert.ok(receipt.context);
    assert.ok(receipt.identityDeadlineAt > Date.now());
    assert.equal((await post(redeem, first)).context, '');
    const binding = await post('/api/bind-context', { context: receipt.context }, receipt.identityDeadlineAt);
    assert.equal(binding.context, receipt.context);
    const reads = t.mock.method(service.searchReader, 'toolTurn');
    finishAfter = Date.now() + 800;
    const result = await post('/api/search', { context: binding.context, query: 'needle' }, finishAfter);
    assert.equal(result.status, 'FOUND');
    assert.equal(reads.mock.callCount(), 1, 'scope and turn resolution share the current identity');
    assert.ok(Date.now() > finishAfter, 'cloud work must outlive the short local deadline');

    await appendTurn('two', 'one');
    assert.equal((await post('/api/search', { context: binding.context, query: 'needle' })).status, 'CONTEXT_MISSING');
    const next = ticket('next', 'two');
    assert.equal((await post(register, next)).registered, true);
    const second = await post(redeem, next);
    assert.ok(second.context && second.context !== receipt.context);
    assert.equal((await post('/api/search', { context: second.context, query: 'needle' }, second.identityDeadlineAt)).status, 'FOUND');
    assert.deepEqual(sent, [['project-space'], ['project-space']]);
    assert.equal(shared.mock.callCount(), 0);
    assert.equal(directory.mock.callCount(), 0);

    const ordinary = { ...ticket('ordinary', 'two'), args: ['list'] };
    assert.equal((await post(register, ordinary)).registered, true);
    assert.ok(shared.mock.callCount() > 0, 'other commands still use the shared capture reader');
});

test('Codex MCP project search uses the isolated reader for binding and pre-send verification', async t => {
    const { service, post, identity } = await fixture(t);
    const shared = t.mock.method(service.codex, 'toolTurn');
    let sends = 0;
    service.cloud.callRaw = async <T>(endpoint: string, input: unknown, _context?: CloudContext, budget?: CloudBudget) => {
        assert.equal(endpoint, 'search/memory');
        assert.deepEqual((input as { space_ids: string[] }).space_ids, ['project-space']);
        await budget?.beforeSend?.();
        sends++;
        return { project_detail_list: {} } as T;
    };
    const { context } = await post('/api/mcp-bind-context', identity);
    assert.ok(context);
    const call = { context, name: 'search_project_memory', arguments: { query: 'needle' } };
    const reads = t.mock.method(service.searchReader, 'toolTurn');
    assert.equal((await post('/api/mcp', call)).status, 'EMPTY');
    assert.equal(reads.mock.callCount(), 2, 'one initial read plus the explicit pre-send recheck');
    assert.equal((await post('/api/mcp', { ...call, arguments: { query: 'needle', space_ids: ['outside'] } })).status, 'OUT_OF_SCOPE');
    assert.equal(sends, 1);
    assert.equal(shared.mock.callCount(), 0);
});

test('an expired Codex search stops waiting for a new turn without cancelling shared capture or issuing a late ticket', async t => {
    const { service, post, appendTurn } = await fixture(t);
    const warm = ticket('warm');
    assert.equal((await post(register, warm)).registered, true);
    await appendTurn('two', 'one');
    let release!: () => void;
    const blocked = new Promise<void>(resolve => { release = resolve; });
    const original = service.codex.flush.bind(service.codex);
    let capture: Promise<boolean> | undefined;
    const flush = t.mock.method(service.codex, 'flush', () => {
        capture = blocked.then(() => original(true));
        return capture;
    });
    const next = ticket('late', 'two');
    try {
        const start = performance.now();
        const failure = await post(register, next, Date.now() + 600, 503);
        assert.equal(failure.code, 'IO_BUSY');
        assert.ok(performance.now() - start < 2500, 'respect the caller deadline instead of starting another full identity budget');
        assert.equal(flush.mock.callCount(), 1);
        assert.ok(capture);
    } finally {
        release();
        await capture;
    }
    assert.ok(service.store.contextForCodex('thread', 'two'));
    assert.equal((await post(redeem, next)).context, '');
    assert.equal(flush.mock.callCount(), 1);
});

test('a confirmed stall interrupts a shared scan wait and rejects new dependent checks only', async t => {
    const { service, post, appendTurn } = await fixture(t);
    const warm = ticket('warm');
    assert.equal((await post(register, warm)).registered, true);
    let stalled = false;
    t.mock.getter(service.io, 'state', () => stalled ? 'stalled' : 'ok');
    // The current mapped turn can still be verified by the independent reader.
    stalled = true;
    assert.ok((await post(redeem, warm)).context);
    stalled = false;
    await appendTurn('two', 'one');
    let release!: () => void;
    const blocked = new Promise<boolean>(resolve => { release = () => resolve(false); });
    const flush = t.mock.method(service.codex, 'flush', () => blocked);
    try {
        const waiting = post(register, ticket('waiting', 'two'), Date.now() + 3000, 503);
        await t.waitFor(() => assert.equal(flush.mock.callCount(), 1), { timeout: 1500 });
        stalled = true;
        service.start();
        assert.equal((await waiting).code, 'IO_STALLED');
        assert.equal((await post(register, ticket('again', 'two'), Date.now() + 3000, 503)).code, 'IO_STALLED');
        assert.equal(flush.mock.callCount(), 1, 'no new scan may start in a known stall');
    } finally {
        release();
    }
});

test('a stalled main file probe only interrupts searches needing fresh DNS, without a cloud retry', async t => {
    const { service } = await fixture(t);
    const upstream = createServer((_req, res) => res.end('connected'));
    upstream.listen(0, '127.0.0.1');
    await once(upstream, 'listening');
    t.after(() => { upstream.closeAllConnections(); upstream.close(); });
    const address = upstream.address();
    assert.ok(address && typeof address !== 'string');
    const url = 'http://localhost:' + address.port;
    const pool = service.cloud.searches;
    const { lookup } = service.searchCloudBudget(new SearchIdentity(), async () => {});
    const send = async (host: string) => (await pool.post(host, {}, '{}', AbortSignal.timeout(3000), lookup)).text();
    assert.equal(await send(url), 'connected');
    t.mock.getter(service.io, 'probeStalled', () => true);
    assert.equal(await send(url), 'connected', 'an established socket needs no DNS');
    assert.equal(await send('http://127.0.0.1:' + address.port), 'connected');
    service.configure({ apiKey: 'fixture', baseUrl: 'http://localhost:1/api' });
    const attempts = t.mock.method(service.cloud.searches, 'post');
    await assert.rejects(service.cloud.call('search/memory', { query: 'needle', space_ids: ['project-space'] }, {},
        service.searchCloudBudget(new SearchIdentity(), async () => {})), { code: 'IO_STALLED' });
    assert.equal(attempts.mock.callCount(), 1);
});

test('queued project search rechecks the source before sending and rejects a superseded turn', async t => {
    const { service, post, appendTurn } = await fixture(t);
    const call = ticket('queued');
    await post(register, call);
    const { context } = await post(redeem, call);
    const reads = t.mock.method(service.searchReader, 'toolTurn');
    let sent = false;
    service.cloud.call = async <T>(_endpoint: string, _input: unknown, _context?: CloudContext, budget?: CloudBudget) => {
        await appendTurn('two', 'one');
        await budget!.beforeSend!();
        sent = true;
        return { content: 'late' } as T;
    };
    assert.equal((await post('/api/search', { context, query: 'needle' })).status, 'CONTEXT_MISSING');
    assert.equal(sent, false);
    assert.equal(reads.mock.callCount(), 2);
});

test('unbound Codex search checks once before personal search and again after the reply', async t => {
    const { service, post, identity } = await fixture(t, false);
    const { context } = await post('/api/bind-context', identity);
    assert.ok(context);
    const reads = t.mock.method(service.searchReader, 'toolTurn');
    let beforeSend = 0;
    service.personal.execute = async command => {
        assert.equal(command, 'search');
        beforeSend = reads.mock.callCount();
        return { ok: true, status: 'FOUND', data: { content: 'hit' }, error: null };
    };
    assert.equal((await post('/api/search', { context, query: 'needle' })).status, 'FOUND');
    assert.equal(beforeSend, 1);
    assert.equal(reads.mock.callCount(), 2);
});
