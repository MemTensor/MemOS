import test from 'node:test';
import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { createServer } from 'node:http';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { adapterInstalled, installAdapter, uninstallAdapter } from '../../../src/adapters/installer.ts';
import { isNativeInstalled } from '../../../src/adapters/_shared/native-install.ts';
import { getProfile } from '../../../src/adapters/registry.ts';

const exec = promisify(execFile);
const cli = new URL('../../../src/cli/index.ts', import.meta.url);

test('Doubao repairs the bundled Skill suite and preserves subsequent user edits on uninstall', async t => {
  const home = await mkdtemp(join(tmpdir(), "memos-doubao's home-"));
  t.after(() => rm(home, { recursive: true, force: true }));
  const profile = getProfile('doubao-work');
  const options = { home, cwd: home };
  assert.equal(await adapterInstalled(profile, options), false);
  const installed = await installAdapter(profile.id, options);
  const skill = join(home, 'DoubaoWork/skills/memos-memory/SKILL.md');
  assert.equal(installed.files.filter(path => path.endsWith('/SKILL.md')).length, 4);
  assert.equal(installed.files.filter(path => path.includes('/references/')).length, 13);
  const command = /^memos search [^\n]+$/m.exec(await readFile(skill, 'utf8'))?.[0];
  assert.ok(command);
  assert.doesNotMatch(command, /--session-id|--conversation-id|--project|ANSWER_MESSAGE_ID/);
  assert.equal(await adapterInstalled(profile, options), true);
  assert.deepEqual((await installAdapter(profile.id, options)).files, installed.files);
  await rm(skill);
  assert.equal(await adapterInstalled(profile, options), true);
  assert.equal(await isNativeInstalled(profile, options), false);
  await installAdapter(profile.id, options);
  await writeFile(skill, 'user-owned');
  assert.equal(await adapterInstalled(profile, options), true);
  assert.equal(await isNativeInstalled(profile, options), false);
  await installAdapter(profile.id, options);
  assert.equal(await readFile(skill, 'utf8'), await readFile(new URL('../../../skills/memos-memory/SKILL.md', import.meta.url), 'utf8'));
  assert.equal(await isNativeInstalled(profile, options), true);
  await writeFile(skill, 'new user edit after repair');
  assert.equal(await isNativeInstalled(profile, options), false);
  await uninstallAdapter(profile.id, options);
  assert.equal(await readFile(skill, 'utf8'), 'new user edit after repair');
  assert.equal(await adapterInstalled(profile, options), false);
});

test('installed Doubao CLI resolves native identity before submitting the literal question to shared search', async t => {
  const home = await mkdtemp(join(tmpdir(), "memos-doubao's home-"));
  t.after(() => rm(home, { recursive: true, force: true }));
  const requests: unknown[] = [];
  const server = createServer(async (req, res) => {
    res.setHeader('Content-Type', 'application/json');
    if (req.url === '/api/health') { res.end(JSON.stringify({ service: 'memos-project-memory-plugin' })); return; }
    let body = '';
    for await (const chunk of req) body += chunk;
    requests.push({ method: req.method, url: req.url, body: JSON.parse(body) });
    res.end(JSON.stringify(req.url === '/api/bind-context' ? { context: 'verified' } : { ok: true, data: { content: 'matched fact' } }));
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const installed = await installAdapter('doubao-work', { home, cwd: home });
  const text = await readFile(installed.files.find(path => path.endsWith('/memos-memory/SKILL.md'))!, 'utf8');
  assert.match(text, /memos search/);
  const query = "How did we handle 'quotes', \n$HOME and spaces?";
  const env = { PATH:process.env.PATH, MEMOS_PM_URL: 'http://127.0.0.1:' + (server.address() as { port: number }).port,
    MEMOS_PM_DATA_DIR: home, MCP_VM_CONVERSATION_ID: '90071992547409931', DOUBAO_OFFICE_ANSWER_MESSAGE_ID: '90071992547409932' };
  const run = (args: string[], environment = env) => exec(process.execPath, [fileURLToPath(cli), 'search', ...args], { env: environment, cwd: home });
  assert.equal(JSON.parse((await run([query])).stdout).data.content, 'matched fact');
  const expectStatus = (status: string) => (error: Error & { stdout?: string }) => JSON.parse(error.stdout!).status === status;
  await assert.rejects(run(['--session-id', 'another', query]), expectStatus('INVALID_QUERY'));
  await assert.rejects(run([query], { ...env, DOUBAO_OFFICE_ANSWER_MESSAGE_ID: '' }), expectStatus('CONTEXT_MISSING'));
  assert.deepEqual(requests, [
    {method:'POST',url:'/api/bind-context',body:{agentType:'doubao-work',nativeSessionId:env.MCP_VM_CONVERSATION_ID,answerId:env.DOUBAO_OFFICE_ANSWER_MESSAGE_ID}},
    {method:'POST',url:'/api/search',body:{context:'verified',query}},
  ]);
});
