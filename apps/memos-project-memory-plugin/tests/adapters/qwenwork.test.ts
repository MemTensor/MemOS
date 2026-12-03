import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, readFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { once } from 'node:events';
import { createLocalServer } from '../../src/server/http.ts';
import { tmpdir } from 'node:os';
import { installAdapter, uninstallAdapter, updateInstalledAdapters } from '../../src/adapters/installer.ts';
import { processHook } from '../../src/adapters/_shared/hooks.ts';
import { PluginService } from '../../src/server/service.ts';
import { readUserIdentity } from '../../src/adapters/_shared/user-identity.ts';

async function fixture(t: test.TestContext) {
  const home = await mkdtemp(join(tmpdir(), 'memos-qwenwork-'));
  t.after(() => rm(home, { recursive: true, force: true }));
  return home;
}
const user = (uuid: string, promptId = uuid) => ({ type: 'user', sessionId: 'engine-session', uuid, promptId,
  timestamp: new Date().toISOString(), message: { role: 'user', content: 'same input' } });

test('QwenWork first installation creates an absent personal root through the Viewer HTTP route and retains it on redeploy', async t => {
  const home = await fixture(t), config = join(home, '.qwenworkcn/settings.json');
  const service = new PluginService(join(home, 'plugin'), { home, codexRoots: [] });
  const server = createLocalServer(service); server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const address = server.address(); assert.ok(address && typeof address !== 'string');
  t.after(async () => { await new Promise<void>(resolve => server.close(() => resolve())); service.close(); });
  const post = async (operation: string, body = {}) => {
    const response = await fetch(`http://127.0.0.1:${address.port}/api/adapters/qwenwork-cn/${operation}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    return { status: response.status, body: await response.json() as any };
  };
  const missing = await post('install');
  assert.equal(missing.status, 400); assert.match(missing.body.error, /指定.*Skill.*目录/);
  await assert.rejects(readFile(config), { code: 'ENOENT' });
  const skills = join(home, '.qwenworkcn/identities', 'a'.repeat(64), 'skills');
  await assert.rejects(readFile(skills), { code: 'ENOENT' });
  await mkdir(join(home, '.qwenworkcn'), { recursive: true });
  const other = { hooks: [{ type: 'command', command: 'echo other' }] };
  await writeFile(config, JSON.stringify({ theme: 'dark', hooks: { Stop: [other] } }));
  const installed = await post('install', { skillDirectory: skills });
  assert.equal(installed.status, 200); assert.equal(installed.body.installed, true);
  assert.equal(installed.body.files.filter((path: string) => path.endsWith('/SKILL.md')).length, 5);
  assert.ok(installed.body.files.filter((path: string) => path.endsWith('.md')).every((path: string) => path.startsWith(skills + '/')));
  assert.match(await readFile(join(skills, 'memos-project-memory/SKILL.md'), 'utf8'), /project/i);
  assert.equal((await post('repair')).status, 200);
  assert.equal((await updateInstalledAdapters({ home }))[0]?.status, 'unchanged');
  const settings = JSON.parse(await readFile(config, 'utf8'));
  assert.equal(settings.hooks.Stop.length, 2);
  assert.equal(settings.hooks.PreCompact, undefined);
  assert.equal(settings.hooks.SubagentStop, undefined);
  const retarget = await post('repair', { skillDirectory: join(home, '.qwenworkcn/identities', 'b'.repeat(64), 'skills') });
  assert.equal(retarget.status, 400); assert.match(retarget.body.error, /原.*目录/);
  await post('uninstall');
  assert.deepEqual(JSON.parse(await readFile(config, 'utf8')), { theme: 'dark', hooks: { Stop: [other] } });
});

test('QwenWork submission uses source identity while unbound and rejects mismatched or incomplete transcripts', async t => {
  const home = await fixture(t), path = join(home, 'hook.jsonl');
  const identities: any[] = [];
  const request = Object.assign(async () => { throw new Error('must not capture unbound content'); }, {
    activation: async () => false,
    createContext: async (identity: any) => { identities.push(identity); return { createContext: 'token', createIdentifiers: 'current launcher' }; },
  });
  const input = { hook_event_name: 'UserPromptSubmit', session_id: 'engine-session', cwd: home, transcript_path: path };
  await writeFile(path, JSON.stringify(user('u1')) + '\n');
  const output: any = await processHook('qwenwork-cn', input, { request });
  assert.match(output.hookSpecificOutput.additionalContext, /current launcher/);
  assert.equal(identities[0].nativeTurnId, 'qwenwork-cn:user:u1');
  assert.doesNotMatch(JSON.stringify(identities), /same input|content|transcript_path/);
  for (const content of [JSON.stringify({ ...user('u2'), sessionId: 'other' }) + '\n', JSON.stringify(user('u1')) + '\n{"type":"user"']) {
    await writeFile(path, content);
    await assert.rejects(processHook('qwenwork-cn', input, { request }));
  }
  assert.equal(identities.length, 3);
  assert.ok(identities.slice(1).every(identity => identity.event === 'turn-end' && !identity.nativeTurnId));
});

test('QwenWork requires an explicit personal target, accepts host layouts without scanning accounts, and rejects disabled hooks', async t => {
  const home = await fixture(t), sdk = join(home, '.qwenworkcn');
  const personal = join(sdk, 'v2/7/identities', '0000000000000001', 'skills');
  await mkdir(join(sdk, 'identities', 'a'.repeat(64)), { recursive: true });
  await assert.rejects(installAdapter('qwenwork-cn', { home }), /指定.*Skill.*目录/);
  const config = join(sdk, 'settings.json');
  await writeFile(config, '{"disableAllHooks":true}');
  await assert.rejects(installAdapter('qwenwork-cn', { home, skillDirectory: personal }), /disabled/);
  await assert.rejects(readFile(join(personal, 'memos-project-memory/SKILL.md')), { code: 'ENOENT' });
  assert.equal(await readFile(config, 'utf8'), '{"disableAllHooks":true}');
  await writeFile(config, '{}');
  for (const skillDirectory of [join(sdk, 'skills'), personal, join(sdk, 'identity-data/v1', 'b'.repeat(64), 'skills')]) {
    const result = await installAdapter('qwenwork-cn', { home, skillDirectory });
    assert.ok(result.files.includes(join(skillDirectory, 'memos-project-memory/SKILL.md')));
    await uninstallAdapter('qwenwork-cn', { home });
  }
  for (const skillDirectory of ['', 'relative/skills', join(sdk, 'skills/builtin'), join(home, 'other/skills'), 42, null]) {
    await assert.rejects(installAdapter('qwenwork-cn', { home, skillDirectory: skillDirectory as string }), /Skill.*目录/);
  }
});

test('shared identity reader preserves Antigravity identities and ignores tool-result user envelopes', async t => {
  const path = join(await fixture(t), 'identity.jsonl');
  await writeFile(path, [
    { type: 'session', id: 'session' },
    { uuid: 'user', timestamp: '2026-11-30T00:00:00Z', message: { role: 'user', content: 'task' } },
    { uuid: 'tool', message: { role: 'user', content: [{ type: 'tool_result', content: 'result' }] } },
  ].map(row => JSON.stringify(row)).join('\n'));
  assert.deepEqual(await readUserIdentity(path, 'session'), { nativeTurnId: 'antigravity:user:user', occurredAt: '2026-11-30T00:00:00.000Z' });
  assert.equal(await readUserIdentity(path, 'wrong-session'), undefined);
});

test('QwenWork live capture deduplicates callbacks, separates submissions and ignores old and continuation user boundaries', async t => {
  const home = await fixture(t), path = join(home, 'hook.jsonl');
  const service = new PluginService(join(home, 'plugin'), { home, codexRoots: [] });
  t.after(() => service.close());
  service.configure({ apiKey: 'fixture-key' });
  const events: any[] = [];
  const request = Object.assign(async (event: any) => { events.push(event); return service.event(event); }, {
    activation: async () => true,
    createContext: async (identity: any) => service.createContext(identity),
  });
  service.store.bindProject('project', home, 'space', service.config.value.baseUrl, 'qwenwork-cn');
  service.cloud.call = async <T>() => ({ topic_detail_list: [] }) as T;
  let rows: any[] = [user('old'), user('u1', 'shared-prompt')];
  const hook = async (name: string, extra = {}) => {
    await writeFile(path, rows.map(row => JSON.stringify(row)).join('\n') + '\n');
    return processHook('qwenwork-cn', { hook_event_name: name, session_id: 'engine-session', cwd: home, transcript_path: path, ...extra }, { request });
  };
  await hook('UserPromptSubmit');
  assert.equal(events[0].nativeTurnId, 'qwenwork-cn:user:u1');
  assert.equal(events[0].records.filter((row: any) => row.sourceId.startsWith('hook:')).length, 0);
  rows.push({ type: 'assistant', sessionId: 'engine-session', uuid: 'tool-call', timestamp: new Date().toISOString(), message: { role: 'assistant', content: [{ type: 'tool_use', id: 'call', name: 'bash', input: { command: 'echo test' } }] } });
  await hook('PreToolUse', { tool_use_id: 'call', tool_name: 'bash' });
  rows.push({ type: 'user', sessionId: 'engine-session', uuid: 'tool-result', timestamp: new Date().toISOString(), message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'call', content: 'test' }] } });
  await hook('PostToolUse', { tool_use_id: 'call', tool_response: 'test' });
  await hook('PostToolUse', { tool_use_id: 'call', tool_response: 'test' });
  assert.equal(service.store.rows('SELECT * FROM traces').length, 3);
  assert.equal(service.store.rows('SELECT * FROM turns').length, 1);
  rows.push(user('missed-submission'));
  rows.push({ type: 'assistant', sessionId: 'engine-session', uuid: 'missed-answer', timestamp: new Date().toISOString(), message: { role: 'assistant', content: 'unobserved task' } });
  rows.push(user('u2', 'shared-prompt'));
  await hook('UserPromptSubmit');
  assert.equal(events.at(-1).nativeTurnId, 'qwenwork-cn:user:u2');
  assert.notEqual(events[0].nativeTurnId, events.at(-1).nativeTurnId);
  rows.push(user('continuation', 'generated-prompt'));
  rows.push({ type: 'assistant', sessionId: 'engine-session', uuid: 'answer', timestamp: new Date().toISOString(), message: { role: 'assistant', content: 'finished' } });
  await hook('Stop', { stop_hook_active: true, last_assistant_message: 'finished' });
  await hook('Stop', { stop_hook_active: true, last_assistant_message: 'finished' });
  assert.equal(service.store.rows('SELECT * FROM turns').length, 2);
  const traces = service.store.rows('SELECT t.nativeKey, r.message FROM traces r JOIN turns t ON t.id=r.conversationId');
  assert.equal(traces.length, 5);
  assert.equal(traces.filter(row => row.nativeKey === 'qwenwork-cn:user:u2').length, 2);
  assert.equal(service.store.rows('SELECT * FROM create_contexts WHERE current=1').length, 0);
  assert.equal(service.store.rows('SELECT * FROM turns WHERE completedAt IS NULL').length, 0);
});
