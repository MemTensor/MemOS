import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, appendFile, rename, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';
import { PluginService } from '../../src/server/service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { installAdapter } from '../../src/adapters/installer.ts';
import { normalizeHook } from '../../src/adapters/_shared/hooks.ts';
import { processHook } from '../../src/adapters/_shared/hooks.ts';
import { Bridge, type Send } from '../../src/adapters/opencode-v1/extension/bridge.ts';

async function fixture(t: TestContext) {
  const home = await mkdtemp(join(tmpdir(), 'pm-automatic-space-'));
  const roots = join(home, '.codex/sessions'), root = join(home, 'project'), data = join(home, 'data');
  await mkdir(roots, { recursive: true }); await mkdir(root);
  await installAdapter('codex-cli', { home });
  let service = new PluginService(data, { home, codexRoots: [roots] });
  let creations = 0;
  const uploads: { session: string; messages: any[]; spaces: string[] }[] = [];
  let create = async () => ({ space_id: 'automatic-space' });
  function configure() {
    service.configure({ apiKey: 'fixture-key', historyLookback: { count: 1, unit: 'days' }, historyTurnLimit: 2 });
    service.cloud.call = async (endpoint, input: any) => {
      if (endpoint === 'create/space') { creations++; assert.deepEqual(input, { space_name: 'project' }); return await create() as any; }
      if (endpoint === 'get/memory') return { topic_detail_list: [] } as any;
      if (endpoint === 'get/status') return { status: 'completed', memory_views: { project: { memory_ids: [] } } } as any;
      assert.equal(endpoint, 'add/message');
      uploads.push({ session: input.conversation_id, messages: input.messages, spaces: input.space_ids });
      return { success: true, task_id: 'task-' + uploads.length } as any;
    };
  }
  configure();
  t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
  const time = (offset: number) => new Date(Date.now() + offset).toISOString();
  const row = (type: string, payload: object, timestamp: string) => JSON.stringify({ type, payload, timestamp }) + '\n';
  const turn = (key: string, at: string, complete = true) => row('event_msg', { type: 'task_started', turn_id: key }, at)
    + row('response_item', { type: 'message', id: key + '-u', role: 'user', content: key + ' question' }, at)
    + (complete ? row('response_item', { type: 'message', id: key + '-a', role: 'assistant', phase: 'final_answer', content: key + ' answer' }, at)
      + row('event_msg', { type: 'task_complete', turn_id: key }, at) : '');
  async function session(id: string, cwd: string, turns: string) {
    const path = join(roots, 'rollout-' + id + '.jsonl');
    await writeFile(path, row('session_meta', { id, cwd, source: 'cli' }, time(-2 * 86400000)) + turns);
    return path;
  }
  const identity = (id: string, key = 'current') => ({ agentType: 'codex-cli', nativeSessionId: id, cwd: '/wrong/tool/cwd',
    event: 'turn-start', nativeTurnId: key, createdAt: time(0) });
  async function drain() { for (let i = 0; i < 10; i++) await service.sync(); }
  async function hook(id: string, path: string) {
    const local = createLocalServer(service); local.listen(0, '127.0.0.1'); await once(local, 'listening');
    const address = local.address(); assert.ok(address && typeof address !== 'string');
    try {
      const entry = fileURLToPath(new URL('../../src/adapters/codex-cli/index.ts', import.meta.url));
      const child = spawn(process.execPath, [entry, 'UserPromptSubmit'], { env: { PATH: process.env.PATH,
        MEMOS_PM_URL: `http://127.0.0.1:${address.port}`, MEMOS_PM_DATA_DIR: data }, stdio: ['pipe', 'pipe', 'pipe'] });
      let output = '', error = '';
      child.stdout.on('data', chunk => { output += chunk; }); child.stderr.on('data', chunk => { error += chunk; });
      child.stdin.end(JSON.stringify({ session_id: id, turn_id: 'current', cwd: '/wrong/tool/cwd', transcript_path: path, hook_event_name: 'UserPromptSubmit' }));
      const [code] = await once(child, 'close'); assert.equal(code, 0, error); assert.ok(output);
    } finally { await new Promise<void>(resolve => local.close(() => resolve())); }
  }
  return { home, roots, root, time, row, turn, session, identity, uploads, drain, hook,
    get service() { return service; }, get creations() { return creations; },
    setCreate(fn: typeof create) { create = fn; },
    async reopen() { await service.stop(); service = new PluginService(data, { home, codexRoots: [roots] }); configure(); } };
}

test('resuming an unbound Codex session creates once, imports eligible project history and uploads the triggering round exactly once', async t => {
  const f = await fixture(t), currentTime = f.time(-1000);
  const path = await f.session('resumed', f.root, f.turn('expired', f.time(-2 * 86400000))
    + f.turn('older', f.time(-60000)) + f.turn('current', currentTime, false));
  await f.session('sibling', f.root, f.turn('newer', f.time(-30000)));
  await f.session('outside', join(f.home, 'outside'), f.turn('outside', f.time(-10000)));
  await f.hook('resumed', path);
  assert.equal(f.creations, 1, 'ordinary turn must initialize the project without a Skill call');
  const scope = f.service.store.memory.resolve('codex-cli', f.root)!;
  assert.ok(scope.enabledAt! <= currentTime, `capture starts ${scope.enabledAt}, current user ${currentTime}`);
  assert.deepEqual(scope.spaceIds, ['automatic-space']);
  assert.equal(f.service.store.rows('SELECT * FROM auto_history_jobs').length, 1);
  assert.equal(f.service.store.row("SELECT state FROM create_contexts WHERE nativeTurnId='current'")?.state, 'ready');
  await f.drain();
  assert.ok(f.service.store.rows("SELECT message FROM traces WHERE json_extract(message,'$.content')='current question'").length, JSON.stringify(f.service.store.rows('SELECT startedAt,endedAt FROM capture_windows')));
  assert.deepEqual(f.uploads.flatMap(batch => batch.messages.map(message => message.content)),
    ['older question', 'older answer', 'newer question', 'newer answer']);
  const answerTime = f.time(0);
  await appendFile(path, f.row('response_item', { type: 'message', id: 'current-a', role: 'assistant', phase: 'final_answer', content: 'current answer' }, answerTime)
    + f.row('event_msg', { type: 'task_complete', turn_id: 'current' }, answerTime));
  await f.service.event(await normalizeHook('codex-cli', { session_id: 'resumed', turn_id: 'current', cwd: f.root, transcript_path: path, hook_event_name: 'Stop' }));
  await f.drain();
  assert.deepEqual(f.uploads.flatMap(batch => batch.messages.map(message => message.content)),
    ['older question', 'older answer', 'newer question', 'newer answer', 'current question', 'current answer']);
  assert.deepEqual(f.uploads.at(-1)!.messages.map(message => message.chat_time), [currentTime, answerTime]);
  await f.reopen(); await f.service.createContext(f.identity('resumed')); await f.drain();
  assert.equal(f.creations, 1);
  assert.equal(f.uploads.flatMap(batch => batch.messages).length, 6);
});

test('simultaneous sessions in one project share one durable creation and one history job', { timeout: 3000 }, async t => {
  const f = await fixture(t);
  await f.session('one', f.root, f.turn('one', f.time(-1000), false));
  await f.session('two', f.root, f.turn('two', f.time(-500), false));
  let release!: () => void, started!: () => void;
  const entered = new Promise<void>(resolve => { started = resolve; });
  const waiting = new Promise<void>(resolve => { release = resolve; });
  f.setCreate(async () => { started(); await waiting; return { space_id: 'automatic-space' }; });
  const first = f.service.createContext(f.identity('one', 'one'));
  await entered;
  const second = f.service.createContext(f.identity('two', 'two'));
  release(); await Promise.all([first, second]);
  assert.equal(f.creations, 1);
  assert.equal(f.service.store.rows('SELECT * FROM auto_history_jobs').length, 1);
  assert.equal(f.service.store.memory.resolve('codex-cli', f.root)?.root, f.root);
});

test('a known created Space survives local binding failure and restart without another creation', async t => {
  const f = await fixture(t);
  await f.session('one', f.root, f.turn('one', f.time(-1000), false));
  f.service.store.db.exec("CREATE TRIGGER fail_auto_history BEFORE INSERT ON auto_history_jobs BEGIN SELECT RAISE(ABORT,'fixture binding failure'); END");
  await f.service.createContext(f.identity('one', 'one'));
  assert.equal(f.creations, 1);
  assert.equal(f.service.store.memory.resolve('codex-cli', f.root), undefined);
  f.service.store.db.exec('DROP TRIGGER fail_auto_history');
  await f.reopen(); await f.service.createContext(f.identity('one', 'one'));
  assert.equal(f.creations, 1);
  assert.deepEqual(f.service.store.memory.resolve('codex-cli', f.root)?.spaceIds, ['automatic-space']);
  assert.equal(f.service.store.rows('SELECT * FROM auto_history_jobs').length, 1);
});

test('unknown cloud outcomes are not retried by the next session or a restart', async t => {
  const f = await fixture(t);
  await f.session('one', f.root, f.turn('one', f.time(-1000), false));
  f.setCreate(async () => { throw Object.assign(new Error('fixture lost receipt'), { uncertain: true }); });
  await f.service.createContext(f.identity('one', 'one'));
  assert.equal(f.creations, 1);
  await f.reopen(); await f.service.createContext(f.identity('one', 'one'));
  assert.equal(f.creations, 1);
  assert.equal(f.service.store.rows("SELECT * FROM bindings WHERE status='uncertain'").length, 1);
});

test('new session startup initializes only installed, configured and unpaused Agents', async t => {
  const f = await fixture(t);
  await f.session('new', f.root, '');
  f.service.configure({ paused: true });
  await f.service.createContext({ ...f.identity('new'), event: 'session-start' });
  assert.equal(f.creations, 0);
  f.service.configure({ paused: false, apiKey: '' });
  await f.service.createContext({ ...f.identity('new'), event: 'session-start' });
  assert.equal(f.creations, 0);
  f.service.configure({ apiKey: 'fixture-key' });
  await f.service.createContext({ ...f.identity('new'), event: 'session-start' });
  assert.equal(f.creations, 1);
  await f.service.createContext({ agentType: 'qwen-code', nativeSessionId: 'uninstalled', cwd: join(f.home, 'other'), event: 'turn-start', turnKey: 'one' });
  assert.equal(f.creations, 1);
});

test('a triggering round completing while create is in flight is covered once across live and history', async t => {
  const f = await fixture(t), userTime = f.time(-1000);
  const path = await f.session('resumed', f.root, f.turn('history', f.time(-60000)) + f.turn('current', userTime, false));
  const answerTime = f.time(0);
  f.setCreate(async () => {
    await appendFile(path, f.row('response_item', { type: 'message', id: 'current-a', role: 'assistant', phase: 'final_answer', content: 'current answer' }, answerTime)
      + f.row('event_msg', { type: 'task_complete', turn_id: 'current' }, answerTime));
    return { space_id: 'automatic-space' };
  });
  await f.service.createContext(f.identity('resumed')); await f.drain();
  assert.deepEqual(f.uploads.flatMap(batch => batch.messages.map(message => message.content)).sort(),
    ['history question', 'history answer', 'current question', 'current answer'].sort());
  await f.reopen(); await f.drain();
  assert.equal(f.uploads.flatMap(batch => batch.messages).length, 4);
});

test('an ordinary Hook turn initializes without a Skill call and preserves the source user time', async t => {
  const f = await fixture(t); await installAdapter('qwen-code', { home: f.home });
  const request = Object.assign((event: any) => f.service.event(event), {
    activation: (agentType: string, cwd: string, nativeSessionId?: string) => f.service.activation({ agentType, cwd, nativeSessionId }),
    createContext: (identity: any) => f.service.createContext(identity),
  });
  const userTime = f.time(-1000), answerTime = f.time(0);
  for (const input of [
    { hook_event_name: 'UserPromptSubmit', prompt: 'ordinary question', timestamp: userTime },
    { hook_event_name: 'Stop', last_assistant_message: 'ordinary answer', timestamp: answerTime },
  ]) await processHook('qwen-code', { session_id: 'native', cwd: f.root, prompt_id: 'current', ...input }, { request });
  await f.drain();
  assert.equal(f.creations, 1);
  assert.deepEqual(f.uploads.flatMap(batch => batch.messages.map(message => [message.content, message.chat_time])),
    [['ordinary question', userTime], ['ordinary answer', answerTime]]);
});

test('the shared extension Bridge passes the native message timestamp into automatic initialization', async t => {
  const f = await fixture(t); await installAdapter('opencode-v1', { home: f.home });
  const send: Send = Object.assign((event: any) => f.service.event(event), {
    activation: (agentType: string, cwd: string, nativeSessionId?: string) => f.service.activation({ agentType, cwd, nativeSessionId }),
    createContext: (identity: any) => f.service.createContext(identity),
  });
  const bridge = new Bridge('opencode-v1', f.root, send), userTime = f.time(-1000), answerTime = f.time(0);
  await bridge.turn('native', 'current', [{ sourceId: 'user', raw: { timestamp: userTime }, message: { role: 'user', content: 'extension question' } }]);
  await bridge.dispatch('native', 'turn-end', [{ sourceId: 'answer', raw: { timestamp: answerTime }, message: { role: 'assistant', content: 'extension answer' } }], 'current');
  await f.drain();
  assert.equal(f.creations, 1);
  assert.deepEqual(f.uploads.flatMap(batch => batch.messages.map(message => [message.content, message.chat_time])),
    [['extension question', userTime], ['extension answer', answerTime]]);
});

test('a Codex user message flushed before its native turn boundary is not lost during initialization', async t => {
  const f = await fixture(t), userTime = f.time(-1000);
  const path = await f.session('early', f.root,
    f.row('response_item', { type: 'message', id: 'early-u', role: 'user', content: 'early question' }, userTime));
  await f.service.createContext(f.identity('early'));
  const answerTime = f.time(0);
  await appendFile(path, f.row('event_msg', { type: 'task_started', turn_id: 'current' }, answerTime)
    + f.row('response_item', { type: 'message', id: 'early-a', role: 'assistant', phase: 'final_answer', content: 'early answer' }, answerTime)
    + f.row('event_msg', { type: 'task_complete', turn_id: 'current' }, answerTime));
  await f.drain();
  assert.deepEqual(f.uploads.flatMap(batch => batch.messages.map(message => [message.content, message.chat_time])),
    [['early question', userTime], ['early answer', answerTime]]);
});

test('an unbound session moved between native source paths can still initialize when resumed', async t => {
  const f = await fixture(t);
  const path = await f.session('moved', f.root, f.turn('current', f.time(-1000), false));
  assert.equal(await f.service.codex.sessionDirectory('moved'), f.root);
  await rename(path, join(f.roots, 'rollout-moved-again.jsonl'));
  await f.service.createContext(f.identity('moved'));
  assert.equal(f.creations, 1);
  assert.deepEqual(f.service.store.memory.resolve('codex-cli', f.root)?.spaceIds, ['automatic-space']);
});
