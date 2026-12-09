import { captureUploads } from '../helpers/capture-uploads.ts';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { spawn, execFile } from 'node:child_process';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { promisify } from 'node:util';
import { join } from 'node:path';
import { PluginService, configureAgent } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';

for (const agent of ['qwen-code', 'qwenwork-cn']) test(`${agent}: real Hook subprocess creates context while unbound and only the following user turn reaches add/message`, async t => {
  const directory = await mkdtemp(join(tmpdir(), 'memos-hook-create-'));
  const service = new PluginService(directory, { home: directory, codexRoots: [] });
  configureAgent(directory, agent);
  t.mock.method(service['automaticSpace'], 'ensure', async () => {});
  service.configure({ apiKey: 'fixture-key' });
  const calls: string[] = [];
  service.cloud.call = async <T>(endpoint: string) => {
    calls.push(endpoint);
    if (endpoint === 'create/space') return { space_id: 'created' } as T;
    assert.equal(endpoint, 'get/memory');
    return { topic_detail_list: [] } as T;
  };
  const server = createLocalServer(service); server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const address = server.address(); assert.ok(address && typeof address !== 'string');
  const url = `http://127.0.0.1:${address.port}`;
  t.after(async () => {
    await new Promise<void>(resolve => server.close(() => resolve())); service.close();
    await rm(directory, { recursive: true, force: true });
  });
  const transcript: unknown[] = [];
  async function hook(name: string, promptId: string, extra: Record<string, unknown>) {
    if (agent === 'qwenwork-cn') {
      const role = name === 'UserPromptSubmit' ? 'user' : 'assistant';
      transcript.push({ type: role, sessionId: 'dialog', uuid: `${promptId}:${role}`, ...(role === 'user' ? { promptId } : {}),
        timestamp: extra.timestamp, message: { role, content: extra.submitted_prompt ?? extra.prompt ?? extra.last_assistant_message } });
      await writeFile(join(directory, 'hook.jsonl'), transcript.map(row => JSON.stringify(row)).join('\n') + '\n');
    }
    const child = spawn(process.execPath, [`src/adapters/${agent}/index.ts`, name], {
      env: { ...process.env, MEMOS_PM_URL: url, MEMOS_PM_DATA_DIR: directory }, stdio: ['pipe', 'pipe', 'pipe'],
    });
    let output = '', errors = '';
    child.stdout.on('data', value => output += value); child.stderr.on('data', value => errors += value);
    child.stdin.end(JSON.stringify({ session_id: 'dialog', cwd: '/session-project', hook_event_name: name, ...(agent === 'qwenwork-cn' ? { transcript_path: join(directory, 'hook.jsonl') } : { prompt_id: promptId }), ...extra }));
    const [code] = await once(child, 'close'); assert.equal(code, 0, errors);
    return output ? JSON.parse(output) : undefined;
  }
  const first = await hook('UserPromptSubmit', 'create-round', { prompt: '创建项目空间', timestamp: new Date().toISOString() });
  const token = first.hookSpecificOutput.additionalContext.match(/create-context: ([^\s]+)/)?.[1];
  assert.ok(token); assert.equal(service.state().sessions.length, 0);
  assert.equal(calls.length, 0);
  const created = await promisify(execFile)(process.execPath, ['src/cli/index.ts', 'space', 'create', '--context', token, '--name', '开发记忆', '--domain', '编程'], {
    env: { ...process.env, MEMOS_PM_URL: url },
  });
  assert.equal(JSON.parse(created.stdout).status, 'CREATED');
  const { uploads, call } = captureUploads();
  service.cloud.call = call;
  await hook('Stop', 'create-round', { last_assistant_message: '空间创建成功', timestamp: new Date().toISOString() });
  await service.sync();
  assert.equal(uploads.length, 0);
  const nextTime = new Date(Date.now() + 1000).toISOString();
  await hook('UserPromptSubmit', 'next-round', { submitted_prompt: '开始开发', timestamp: nextTime });
  await hook('Stop', 'next-round', { last_assistant_message: '开发完成', timestamp: nextTime });
  await service.sync();
  assert.equal(uploads.length, 1);
  assert.deepEqual(uploads[0]!.messages.map(message => message.content), ['开始开发', '开发完成']);
});
