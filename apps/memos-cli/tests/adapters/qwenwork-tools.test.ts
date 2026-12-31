import test from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { spawn } from 'node:child_process';
import { appendFile, mkdir, mkdtemp, rm, symlink } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { createLocalServer } from '../../src/server/http.ts';
import { PluginService, accountSpaces } from '../helpers/configured-service.ts';

const agentType = 'qwenwork-cn';
const cliArgs = ['space', 'list', '--scope', 'project'];
const cli = fileURLToPath(new URL('../../src/cli/index.ts', import.meta.url));
const bash = 'mcp__workspace__bash', topics = 'mcp__memos__list_topics';

async function fixture(t: test.TestContext) {
  const home = await mkdtemp(join(tmpdir(), 'qwen-tools-'));
  const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
  service.configure({ apiKey: 'fixture' });
  accountSpaces(service, 'A', 'B');
  service.cloud.call = async <T>(_endpoint: string, body: any) =>
    ({ total: 1, topic_detail_list: [{ id: 'topic', space_id: body.space_id }] }) as T;
  service.cloud.callRaw = async <T>() => ({ project_detail_list: {} }) as T;
  const server = createLocalServer(service);
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  t.after(async () => {
    await new Promise<void>(done => server.close(() => done()));
    service.close(); await rm(home, { recursive: true, force: true });
  });
  const address = server.address(); assert.ok(address && typeof address !== 'string');
  const env = { HOME: home, PATH: process.env.PATH, MEMOS_PM_URL: 'http://127.0.0.1:' + address.port, MEMOS_PM_DATA_DIR: join(home, 'data') };
  const executable = join(home, 'memos');
  await symlink(cli, executable);
  async function invoke(args: string[], input?: unknown, extra = {}) {
    const child = spawn(process.execPath, args, { env: { ...env, ...extra }, stdio: 'pipe' });
    let out = '', err = '';
    child.stdout.on('data', chunk => out += chunk);
    child.stderr.on('data', chunk => err += chunk);
    child.stdin.end(input === undefined ? '' : JSON.stringify(input) + '\n');
    const [code] = await once(child, 'close');
    assert.ok(code === 0 || (args[0] === cli && code === 1), err);
    assert.equal(err, '');
    return out.trim() ? JSON.parse(out) : undefined;
  }
  const mcp = async (args: unknown, meta: unknown = { progressToken: 1 }) =>
    (await invoke(['src/mcp/server.ts', '--agent', agentType], { jsonrpc: '2.0', id: 1, method: 'tools/call',
      params: { name: 'list_topics', arguments: args, _meta: meta } })).result.structuredContent;
  async function session(space: string) {
    const cwd = join(home, space), session_id = 'session-' + space, transcript_path = join(home, space + '.jsonl');
    await mkdir(cwd);
    service.store.bindProject(space, cwd, space, service.config.value.baseUrl, agentType);
    const hook = (hook_event_name: string, fields = {}) => invoke(['src/adapters/qwenwork-cn/index.ts', hook_event_name],
      { hook_event_name, session_id, cwd, transcript_path, ...fields });
    const append = (type: string, uuid: string, content: unknown, promptId?: string) =>
      appendFile(transcript_path, JSON.stringify({ type, sessionId: session_id, uuid, promptId,
        timestamp: new Date().toISOString(), message: { role: type, content } }) + '\n');
    const submit = async (uuid: string) => {
      await append('user', uuid, 'list bindings', 'msg_' + uuid);
      await hook('UserPromptSubmit', { prompt: 'list bindings' });
    };
    await submit('user-1');
    const pre = async (id: string, name: string, input: unknown, extra = {}) => {
      await append('assistant', 'assistant-' + id, [{ type: 'tool_use', name, input, id }]);
      const output = await hook('PreToolUse', { tool_use_id: id, tool_name: name, tool_input: input, ...extra });
      assert.equal(output?.hookSpecificOutput?.permissionDecision, undefined);
      return output?.hookSpecificOutput?.updatedInput;
    };
    return { pre, hook, submit, cwd };
  }
  return { session, mcp, executable, invoke };
}

test('QwenWork workspace Bash carries the exact project to the CLI once, including the absolute npm link', async t => {
  const { session, executable, invoke } = await fixture(t);
  const { pre, cwd } = await session('A');
  for (const [id, bin] of [['absolute', executable], ['bare', 'memos']]) {
    const command = bin + ' ' + cliArgs.join(' ');
    const updated = await pre(id, bash, { command });
    assert.ok(updated?.command.endsWith(' ' + command), 'missing Bash input replacement');
    const carrier = /^MEMOS_PM_TOOL_CALL='([^']+)' /.exec(updated.command)?.[1];
    assert.ok(carrier);
    const env = { MEMOS_PM_TOOL_CALL: carrier };
    assert.equal((await invoke([cli, 'space', 'list'], undefined, env)).status, 'CONTEXT_MISSING');
    const result = await invoke([cli, ...cliArgs], undefined, env);
    assert.equal(result.status, 'FOUND'); assert.equal(result.data.root, cwd);
    assert.equal(result.data.spaces[0].spaceId, 'A');
    assert.equal((await invoke([cli, ...cliArgs], undefined, env)).status, 'CONTEXT_MISSING');
  }
  assert.equal(await pre('compound', bash, { command: 'memos search hi | cat' }), undefined);
  assert.equal(await pre('foreign', bash, { command: '/elsewhere/memos search hi' }), undefined);
});

test('QwenWork stdio MCP isolates concurrent identical calls, rejects edits, stale turns and replay', async t => {
  const { session, mcp } = await fixture(t);
  const a = await session('A'), b = await session('B');
  const args = { size: 1 };
  const [one, two] = await Promise.all([a.pre('same', topics, args), b.pre('same', topics, args)]);
  assert.ok(one && two, 'missing MCP input replacement');
  assert.notDeepEqual(one, two);
  assert.doesNotMatch(JSON.stringify(one), /session-A|user-1|mcp\./);
  assert.equal((await mcp({ ...one, size: 2 })).status, 'CONTEXT_MISSING');
  assert.equal((await mcp(one, { sessionId: 'other' })).status, 'CONTEXT_MISSING');
  const [left, right] = await Promise.all([mcp(one), mcp(two)]);
  assert.equal(left.data.topic_detail_list[0].space_id, 'A');
  assert.equal(right.data.topic_detail_list[0].space_id, 'B');
  assert.equal((await mcp(one)).status, 'CONTEXT_MISSING');
  const cancelled = await a.pre('cancelled', topics, args);
  await a.hook('PostToolUseFailure', { tool_name: topics, tool_use_id: 'cancelled', tool_input: cancelled });
  assert.equal((await mcp(cancelled)).status, 'CONTEXT_MISSING');
  const old = await a.pre('old', topics, args);
  await a.submit('user-2');
  assert.equal((await mcp(old)).status, 'CONTEXT_MISSING');
  assert.equal(await a.pre('child', topics, args, { agent_id: 'child' }), undefined);
  assert.equal(await a.pre('conflict', topics, args, { tool_use_id: 'missing' }), undefined);
  assert.equal(await a.pre('unknown', 'mcp__other__list_topics', args), undefined);
});
