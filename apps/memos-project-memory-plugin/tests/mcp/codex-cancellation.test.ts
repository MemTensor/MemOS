import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createServer } from 'node:http';
import { createInterface } from 'node:readline';
import test, { type TestContext } from 'node:test';
import { fileURLToPath } from 'node:url';
import { LOCAL_API_VERSION } from '../../src/runtime/revision.ts';

async function fixture(t: TestContext, holdHealth = false) {
    const calls: string[] = [], closed: string[] = [], replies: string[] = [];
    const server = createServer(async (req, res) => {
        if (req.url === '/api/health') {
            if (holdHealth) {
                calls.push('health');
                res.on('close', () => closed.push('health'));
                return;
            }
            res.end(JSON.stringify({ service: 'memos-project-memory-plugin', apiVersion: LOCAL_API_VERSION }));
            return;
        }
        let raw = '';
        for await (const chunk of req) raw += chunk;
        const body = JSON.parse(raw), bind = req.url === '/api/mcp-bind-context';
        const id = bind ? body.nativeTurnId : body.context;
        const stage = bind ? 'bind' : 'run';
        calls.push(stage + '/' + id);
        if (id === stage) {
            res.on('close', () => closed.push(id));
            return;
        }
        res.end(JSON.stringify(bind ? { context: id } : { ok: true, status: 'OK' }));
    });
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    const child = spawn(process.execPath, [fileURLToPath(new URL('../../src/mcp/server.ts', import.meta.url))], {
        env: { MEMOS_PM_URL: 'http://127.0.0.1:' + address.port }, timeout: 10000,
    });
    const exit = once(child, 'close');
    t.after(async () => {
        if (child.exitCode === null) child.kill();
        await exit;
        server.closeAllConnections();
        server.close();
    });
    const output = createInterface({ input: child.stdout });
    const send = (request: object) => child.stdin.write(JSON.stringify({ jsonrpc: '2.0', ...request }) + '\n');
    // Start the cancellation checks only once the real MCP process is listening.
    const ready = once(output, 'line');
    send({ id: 'ready', method: 'ping' });
    const [reply] = await Promise.race([ready, exit]);
    assert.equal(JSON.parse(String(reply)).id, 'ready');
    output.on('line', line => replies.push(JSON.parse(line).id));
    const call = (id: string, write = false) => send({ id, method: 'tools/call', params: {
        name: write ? 'add_conclusions' : 'search_project_memory',
        arguments: write ? { conclusions: ['confirmed'] } : { query: id },
        _meta: { nativeSessionId: 'thread', nativeTurnId: id },
    } });
    const cancel = (requestId: string) => send({ method: 'notifications/cancelled', params: { requestId } });
    return { call, cancel, calls, replies, closed, end: () => child.stdin.end(), exit };
}

test('Codex MCP cancels active and queued searches only, and keeps later calls ordered', async t => {
    const f = await fixture(t);
    f.call('bind');
    await t.waitFor(() => assert.deepEqual(f.calls, ['bind/bind']), { timeout: 5000 });
    f.call('queued');
    f.call('write', true);
    f.cancel('write');
    f.cancel('queued');
    f.cancel('bind');
    f.call('run');
    await t.waitFor(() => assert.deepEqual(f.closed, ['bind']), { timeout: 1800 });
    await t.waitFor(() => assert.equal(f.calls.at(-1), 'run/run'));
    f.cancel('run');
    f.call('next');
    await t.waitFor(() => assert.deepEqual(f.closed, ['bind', 'run']), { timeout: 1800 });
    await t.waitFor(() => assert.deepEqual(f.replies, ['write', 'next']));
    assert.deepEqual(f.calls, ['bind/bind', 'bind/write', 'run/write', 'bind/run', 'run/run', 'bind/next', 'run/next']);
});

test('closing Codex MCP input during binding stops the search without a late response', async t => {
    const f = await fixture(t);
    f.call('bind');
    await t.waitFor(() => assert.deepEqual(f.calls, ['bind/bind']), { timeout: 5000 });
    f.call('queued');
    f.end();
    await t.waitFor(() => assert.deepEqual(f.closed, ['bind']), { timeout: 1800 });
    assert.equal((await f.exit)[0], 0);
    assert.deepEqual(f.calls, ['bind/bind']);
    assert.deepEqual(f.replies, []);
});

test('Codex MCP cancellation interrupts service discovery before sending any identity', async t => {
    const f = await fixture(t, true);
    f.call('discover');
    await t.waitFor(() => assert.deepEqual(f.calls, ['health']), { timeout: 5000 });
    f.cancel('discover');
    await t.waitFor(() => assert.deepEqual(f.closed, ['health']), { timeout: 1500 });
    f.end();
    assert.equal((await f.exit)[0], 0);
    assert.deepEqual(f.calls, ['health']);
    assert.deepEqual(f.replies, []);
});
