import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, readFile, rm, symlink } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { installAdapter, uninstallAdapter } from '../../src/adapters/installer.ts';
import { object } from '../../src/adapters/_shared/transcript.ts';
import { readUserIdentity, userIdentity } from '../../src/adapters/_shared/user-identity.ts';
import { qwenworkRecords } from '../../src/adapters/qwenwork-cn/capture.ts';
import { engineRecords } from '../../src/adapters/qwenwork-cn/engine.ts';
import { normalizeHook, processHook } from '../../src/adapters/_shared/hooks.ts';
import { PluginService } from '../helpers/configured-service.ts';

async function fixture(t: test.TestContext) {
  const home = await mkdtemp(join(tmpdir(), 'memos-qwenwork-'));
  t.after(() => rm(home, { recursive: true, force: true }));
  return home;
}
const user = (uuid: string, promptId = uuid) => ({ type: 'user', sessionId: 'engine-session', uuid, promptId,
  timestamp: new Date().toISOString(), message: { role: 'user', content: 'same input' } });

test('QwenWork creates the documented Skill directory on first install and keeps it on update', async t => {
  const home = await fixture(t), sdk = join(home, '.qwenworkcn');
  const entry = join(sdk, 'skills/memos-memory/SKILL.md');
  const first = await installAdapter('qwenwork-cn', { home });
  assert.ok(first.files.includes(entry));
  assert.equal(first.files.filter(file => file.endsWith('/SKILL.md')).length, 4);
  assert.ok(await readFile(entry, 'utf8'));
  assert.ok(await readFile(join(sdk, 'mcp.json'), 'utf8'));
  await mkdir(join(sdk, 'v2/7/identities', 'a'.repeat(16), 'skills'), { recursive: true });
  assert.ok((await installAdapter('qwenwork-cn', { home })).files.includes(entry));
});

test('QwenWork keeps using the existing default when identity storage contains only unrelated account data', async t => {
  const home = await fixture(t), sdk = join(home, '.qwenworkcn');
  const account = join(sdk, 'identity-data/v1', 'a'.repeat(64));
  await mkdir(join(account, 'openyida/auth'), { recursive: true });
  await assert.rejects(installAdapter('qwenwork-cn', { home }), /personal Skill directory/);
  await mkdir(join(sdk, 'skills'), { recursive: true });
  const first = await installAdapter('qwenwork-cn', { home });
  assert.equal(first.files.filter(file => file.endsWith('/SKILL.md')).length, 4);
  assert.ok(first.files.includes(join(sdk, 'skills/memos-memory/SKILL.md')));
  assert.ok(first.files.includes(join(sdk, 'mcp.json')));
  assert.deepEqual((await installAdapter('qwenwork-cn', { home })).files, first.files);
  await uninstallAdapter('qwenwork-cn', { home });
  assert.deepEqual((await installAdapter('qwenwork-cn', { home })).files, first.files);
  await assert.rejects(readFile(join(account, 'mcp.json')), { code: 'ENOENT' });
});

test('QwenWork refuses an ambiguous account Skill link even alongside unrelated account data', async t => {
  const home = await fixture(t), sdk = join(home, '.qwenworkcn');
  await mkdir(join(sdk, 'skills'), { recursive: true });
  await mkdir(join(sdk, 'identity-data/v1', 'a'.repeat(64), 'openyida'), { recursive: true });
  const account = join(sdk, 'identity-data/v1', 'b'.repeat(64));
  await mkdir(account);
  await symlink(join(home, 'missing'), join(account, 'skills'), 'dir');
  await assert.rejects(installAdapter('qwenwork-cn', { home }), /personal Skill directory/);
  await assert.rejects(readFile(join(sdk, 'settings.json')), { code: 'ENOENT' });
});

test('QwenWork uses an identity-scoped runtime home and never guesses from old account folders', async t => {
  const home = await fixture(t), sdk = join(home, '.qwenworkcn');
  const previous = process.env.QWEN_HOME;
  t.after(() => { if (previous === undefined) delete process.env.QWEN_HOME; else process.env.QWEN_HOME = previous; });
  await mkdir(join(sdk, 'skills'), { recursive: true });
  for (const path of ['v2/7/identities/' + 'a'.repeat(16), 'identity-data/v1/' + 'b'.repeat(64), 'identities/' + 'c'.repeat(64)]) {
    const identity = join(sdk, path);
    await mkdir(join(identity, 'skills'), { recursive: true });
    process.env.QWEN_HOME = join(home, '.qwen');
    await assert.rejects(installAdapter('qwenwork-cn', { home }), /personal Skill directory/);
    await assert.rejects(readFile(join(sdk, 'skills/memos-memory/SKILL.md')), { code: 'ENOENT' });
    process.env.QWEN_HOME = join(identity, '.harness/flash-cli/config/session/home');
    const result = await installAdapter('qwenwork-cn', { home });
    assert.ok(result.files.includes(join(identity, 'skills/memos-memory/SKILL.md')));
    assert.ok(await readFile(join(identity, 'mcp.json'), 'utf8'));
    delete process.env.QWEN_HOME;
    assert.ok((await installAdapter('qwenwork-cn', { home })).files.includes(join(identity, 'skills/memos-memory/SKILL.md')));
    await uninstallAdapter('qwenwork-cn', { home });
    await rm(identity, { recursive: true, force: true });
  }
});

test('QwenWork automatic installation rejects a redirected Skill directory outside its SDK', async t => {
  const home = await fixture(t), sdk = join(home, '.qwenworkcn');
  await mkdir(sdk);
  await symlink(home, join(sdk, 'skills'), 'dir');
  await assert.rejects(installAdapter('qwenwork-cn', { home }), /Skill directory/);
  await assert.rejects(readFile(join(home, 'memos-memory/SKILL.md')), { code: 'ENOENT' });
});

test('QwenWork accepts explicit host layouts without scanning accounts and rejects disabled hooks', async t => {
  const home = await fixture(t), sdk = join(home, '.qwenworkcn');
  const personal = join(sdk, 'v2/7/identities', '0000000000000001', 'skills');
  await mkdir(join(sdk, 'identities', 'a'.repeat(64)), { recursive: true });
  await assert.rejects(installAdapter('qwenwork-cn', { home }), /personal Skill.*path|personal Skill.*directory/);
  const config = join(sdk, 'settings.json');
  await writeFile(config, '{"disableAllHooks":true}');
  await assert.rejects(installAdapter('qwenwork-cn', { home, skillDirectory: personal }), /disabled/);
  await assert.rejects(readFile(join(personal, 'memos-memory/SKILL.md')), { code: 'ENOENT' });
  assert.equal(await readFile(config, 'utf8'), '{"disableAllHooks":true}');
  await writeFile(config, '{}');
  for (const skillDirectory of [join(sdk, 'skills'), personal, join(sdk, 'identity-data/v1', 'b'.repeat(64), 'skills')]) {
    const result = await installAdapter('qwenwork-cn', { home, skillDirectory });
    assert.ok(result.files.includes(join(skillDirectory, 'memos-memory/SKILL.md')));
    await uninstallAdapter('qwenwork-cn', { home });
  }
  for (const skillDirectory of ['', 'relative/skills', join(sdk, 'skills/builtin'), join(home, 'other/skills'), 42, null]) {
    await assert.rejects(installAdapter('qwenwork-cn', { home, skillDirectory: skillDirectory as string }), /Skill.*directory/);
  }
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
  const traces = service.store.rows('SELECT t.nativeKey, r.message, r.raw FROM traces r JOIN turns t ON t.id=r.conversationId');
  assert.equal(traces.length, 5);
  for (const trace of traces) {
    const uuid = JSON.parse(String(trace.raw)).uuid;
    const source = rows.find(row => row.uuid === uuid);
    assert.ok(source, uuid);
    assert.equal(JSON.parse(String(trace.message)).chat_time, source.timestamp, uuid);
  }
  assert.equal(traces.filter(row => row.nativeKey === 'qwenwork-cn:user:u2').length, 2);
  assert.equal(service.store.rows('SELECT * FROM create_contexts WHERE current=1').length, 0);
  assert.equal(service.store.rows('SELECT * FROM turns WHERE completedAt IS NULL').length, 0);
});

test('QwenWork bundled engine admits the submitted prompt before persistence and ignores tool continuations', async t=>{
 const home=await fixture(t),path=join(home,'session.jsonl'),created:any[]=[],events:any[]=[];
 const request=Object.assign(async(event:any)=>{events.push(event);return {sessionId:'s',conversationId:'turn',context:'',overview:''};},{createContext:async(input:any)=>{created.push(input);return {createContext:'private'};}});
 const hook={session_id:'s',cwd:home,hook_event_name:'UserPromptSubmit',prompt_id:'s########0',transcript_path:path};
 await processHook('qwenwork-cn',{...hook,prompt:'question',submitted_prompt:'question'},{request});
 await processHook('qwenwork-cn',{...hook,prompt:''},{request});
 assert.equal(created.length,1);assert.equal(created[0].nativeTurnId,'s########0');assert.equal(events[0].userInput,'question');
});

test('QwenWork native shell binds only the exact engine session and prompt and rejects mixed origins',async()=>{
 const {projectContext}=await import('../../src/cli/context.ts');
 const env={QWEN_HOME:'/fixture/.qwenworkcn',QWEN_CODE_SESSION_ID:'s',QWEN_CODE_PROMPT_ID:'s########0'};
 const calls:any[]=[];const request=async<T>(path:string,body:any)=>{calls.push({path,body});return {context:'token'} as T;};
 assert.deepEqual(await projectContext(request,env),{context:'token'});
 assert.deepEqual(calls[0].body,{agentType:'qwenwork-cn',nativeSessionId:'s',nativeTurnId:'s########0'});
 for(const bad of [{QWEN_CODE_PROMPT_ID:'foreign########0'},{QWEN_CODE_AGENT_ID:'child'},{CODEX_THREAD_ID:'foreign'},{QWEN_HOME:'/fixture/.qwen'}])
  assert.ok('error' in await projectContext(request,{...env,...bad}));
 assert.equal(calls.length,1);
});

test('QwenWork keeps the submitted identity and response across an internal summary', async t => {
  const home = await fixture(t), path = join(home, 'compact.jsonl');
  const service = new PluginService(join(home, 'plugin'), { home, codexRoots: [] });
  t.after(() => service.close());
  service.store.bindProject('project', home, 'space', service.config.value.baseUrl, 'qwenwork-cn');
  const question = { ...user('question'), message: { role: 'user', content: '<summary>quoted by user</summary>' } };
  const summary = { ...user('summary'), isCompactSummary: true };
  const answer = { type: 'assistant', sessionId: 'engine-session', uuid: 'answer', timestamp: new Date().toISOString(), message: { role: 'assistant', content: 'answer' } };
  const rows = [question, summary, answer];
  await writeFile(path, rows.map(row => JSON.stringify(row)).join('\n') + '\n');
  const key = 'qwenwork-cn:user:question';
  assert.equal(userIdentity(summary, 'qwenwork-cn'), undefined);
  assert.deepEqual(await readUserIdentity(path, 'engine-session', 'qwenwork-cn'), { nativeTurnId: key });
  const input = { session_id: 'engine-session', cwd: home, transcript_path: path };
  const start = await normalizeHook('qwenwork-cn', { ...input, hook_event_name: 'UserPromptSubmit' });
  assert.equal(start.nativeTurnId, key);
  const session = service.store.registerSession(start);
  service.store.startTurn(session.id, key);
  const stop = await normalizeHook('qwenwork-cn', { ...input, hook_event_name: 'Stop' });
  const kept = qwenworkRecords(service.store, stop);
  assert.deepEqual(kept.map(record => [object(record.raw).uuid, record.nativeTurnId]), [['question', key], ['answer', key]]);
  service.store.capture(session.id, kept);
  const stored = service.store.rows('SELECT message FROM traces WHERE sessionId=? ORDER BY id', session.id);
  assert.deepEqual(stored.map(row => {
    const message = JSON.parse(String(row.message));
    return [message.content, message.chat_time];
  }), [question, answer].map(row => [row.message.content, row.timestamp]));

  const engineKey = 'engine-session########2';
  service.store.startTurn(session.id, engineKey);
  const recovered = qwenworkRecords(service.store, { ...stop, nativeTurnId: engineKey,
    raw: { session_id: 'engine-session', prompt_id: engineKey, engineResolved: true },
    records: stop.records?.map(record => ({ ...record, nativeTurnId: engineKey })),
  }, true);
  assert.deepEqual(recovered.map(record => object(record.raw).uuid), ['question', 'answer']);
});

test('Qwen engine retains the UUID chain through compaction without capturing the internal messages', () => {
  const sid = 'engine-session', key = sid + '########1';
  const records = [
    { uuid: 'question', type: 'user', provenance: 'real_user' },
    { uuid: 'boundary', parentUuid: 'question', type: 'system', subtype: 'compact_boundary' },
    { uuid: 'summary', parentUuid: 'boundary', type: 'user', provenance: 'real_user', isCompactSummary: true },
    { uuid: 'answer', parentUuid: 'summary', type: 'assistant' },
  ].map(row => ({ sourceId: row.uuid, raw: { ...row, sessionId: sid, message: { parts: [{ text: row.uuid }] } } }));
  const event = { agentType: 'qwenwork-cn', raw: {}, cwd: '/project', nativeSessionId: sid, nativeTurnId: key, event: 'turn-end' as const, records };
  assert.deepEqual(engineRecords(event, 'question').map(r => [r.message?.content, r.nativeTurnId]), [['question', key], ['answer', key]]);
  assert.deepEqual(engineRecords(event, 'summary'), []);
});
