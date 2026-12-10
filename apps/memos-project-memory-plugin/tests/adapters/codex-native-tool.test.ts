import test from 'node:test';
import assert from 'node:assert/strict';
import { handleCodexMcp, codexNativeIdentity } from '../../src/adapters/codex-cli/mcp.ts';

const meta = (session = 'native-session', turn = 'native-turn') => ({ threadId: session, 'x-codex-turn-metadata': { thread_id: session, session_id: session, turn_id: turn } });
const call = (metadata: unknown = meta(), args: unknown = { args: ['search', '--query', 'question'] }) => ({ jsonrpc: '2.0', id: 7, method: 'tools/call', params: { name: 'memos', arguments: args, _meta: metadata } });

test('Codex exposes one business-only tool and gets exact session/turn solely from native metadata', async () => {
  const seen: unknown[] = [];
  const deps = { context: async (identity: unknown) => { seen.push(identity); return 'private-token'; }, run: async (args: unknown, token: string) => { seen.push({ args, token }); return { ok: true, status: 'FOUND', data: { content: 'personal + project' }, error: null }; } };
  const list = await handleCodexMcp({ jsonrpc: '2.0', id: 1, method: 'tools/list' }, deps);
  assert.equal(list!.result.tools.length, 1);
  assert.equal(list!.result.tools[0].name, 'memos');
  assert.deepEqual(Object.keys(list!.result.tools[0].inputSchema.properties), ['args']);
  const response = await handleCodexMcp(call(), deps);
  assert.deepEqual(seen, [{ agentType: 'codex-cli', nativeSessionId: 'native-session', nativeTurnId: 'native-turn' }, { args: ['search', '--query', 'question'], token: 'private-token' }]);
  assert.match(JSON.stringify(response), /personal \+ project/);
  assert.doesNotMatch(JSON.stringify(response), /private-token|native-session|native-turn/);
});

test('Codex fails closed for absent/conflicting native identities and model supplied identity fields', async () => {
  let invoked = 0;
  const deps = { context: async () => { invoked++; return 'private'; }, run: async () => { invoked++; return { ok: true }; } };
  for (const metadata of [{}, { threadId: 's' }, { 'x-codex-turn-metadata': { turn_id: 't' } }, { ...meta(), threadId: 'other' }, { ...meta(), 'x-codex-turn-metadata': { ...meta()['x-codex-turn-metadata'], session_id: 'other' } }]) {
    const response = await handleCodexMcp(call(metadata), deps);
    assert.equal(response!.result.isError, true);
  }
  for (const args of [{ args: ['search'], context: 'override' }, { args: ['search'], _meta: meta() }, { args: 'search' }]) {
    const response = await handleCodexMcp(call(meta(), args), deps);
    assert.equal(response!.result.isError, true);
  }
  assert.equal(invoked, 0);
  assert.equal(codexNativeIdentity(meta())!.nativeTurnId, 'native-turn');
});

test('Codex preserves request identifiers, handles initialization, and never resolves unknown tools or stale contexts', async () => {
  let invoked = 0;
  const deps = { context: async () => '', run: async () => { invoked++; return { ok: true }; } };
  const init = await handleCodexMcp({ jsonrpc: '2.0', id: 'initialize', method: 'initialize', params: { protocolVersion: '2025-03-26' } }, deps);
  assert.equal(init!.id, 'initialize');
  assert.ok(init!.result.capabilities.tools);
  assert.equal(await handleCodexMcp({ jsonrpc: '2.0', method: 'notifications/initialized' }, deps), undefined);
  const response = await handleCodexMcp(call(), deps);
  assert.equal(response!.id, 7);
  assert.equal(response!.result.isError, true);
  assert.equal(invoked, 0);
  const unknown = await handleCodexMcp({ ...call(), params: { name: 'other', arguments: {}, _meta: meta() } }, deps);
  assert.equal(unknown!.result.isError, true);
});

test('Codex stdio routes native metadata privately through bind-context and the existing CLI search', async t => {
  const { createServer } = await import('node:http');
  const { once } = await import('node:events');
  const { spawn } = await import('node:child_process');
  const { mkdtemp, rm } = await import('node:fs/promises');
  const { fileURLToPath } = await import('node:url');
  const home = await mkdtemp('/tmp/memos-codex-stdio-');
  const requests: Array<{path: string; body: unknown}> = [];
  const server = createServer(async (req, res) => {
    let raw = ''; for await (const chunk of req) raw += chunk;
    const body = raw ? JSON.parse(raw) : undefined;
    if (req.url === '/api/health') { res.end(JSON.stringify({ service: 'memos-project-memory-plugin' })); return; }
    requests.push({ path: req.url!, body });
    res.setHeader('content-type', 'application/json');
    if (req.url === '/api/bind-context') res.end(JSON.stringify({ context: 'server-private-token' }));
    else if (req.url === '/api/search') res.end(JSON.stringify({ ok: true, status: 'FOUND', data: { content: 'personal + project' }, error: null }));
    else { res.statusCode = 404; res.end('{}'); }
  });
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const address = server.address(); assert.ok(address && typeof address !== 'string');
  const child = spawn(process.execPath, [fileURLToPath(new URL('../../src/adapters/codex-cli/mcp.ts', import.meta.url))], { env: { PATH: process.env.PATH, HOME: home, MEMOS_PM_DATA_DIR: home, MEMOS_PM_URL: `http://127.0.0.1:${address.port}` }, stdio: ['pipe', 'pipe', 'pipe'] });
  t.after(async () => { if (child.exitCode === null) child.kill(); await new Promise<void>(resolve => server.close(() => resolve())); await rm(home, { recursive: true, force: true }); });
  let stdout = '', stderr = '';
  child.stdout.on('data', chunk => stdout += chunk); child.stderr.on('data', chunk => stderr += chunk);
  child.stdin.end([JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize', params: { protocolVersion: '2025-03-26' } }), JSON.stringify(call())].join('\n') + '\n');
  const [code] = await once(child, 'close'); assert.equal(code, 0, stderr);
  const replies = stdout.trim().split('\n').map(line => JSON.parse(line));
  assert.equal(replies[1].id, 7);
  assert.match(replies[1].result.content[0].text, /personal \+ project/);
  assert.doesNotMatch(stdout, /server-private-token|native-session|native-turn/);
  assert.deepEqual(requests, [
    { path: '/api/bind-context', body: { agentType: 'codex-cli', nativeSessionId: 'native-session', nativeTurnId: 'native-turn' } },
    { path: '/api/bind-context', body: { context: 'server-private-token' } },
    { path: '/api/search', body: { context: 'server-private-token', query: 'question' } },
  ]);
});
