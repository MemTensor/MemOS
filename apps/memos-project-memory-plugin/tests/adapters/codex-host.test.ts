import assert from 'node:assert/strict';
import test from 'node:test';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { codexHost, selectCodexHost } from '../../src/adapters/codex-cli/host.ts';
import { listAgents } from '../../src/adapters/installer.ts';
import { codexAuthorization } from '../../src/adapters/codex-cli/authorization.ts';

test('Codex checks the running desktop first, then PATH, then installed bundles', async () => {
  const app = '/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex';
  const checked: string[] = [];
  const version = async (command: string) => {
    checked.push(command);
    return command === app ? 'codex-cli 0.180.0-alpha.5.1' : 'codex-cli 0.149.0';
  };
  const bundles = [{ executable: app, source: 'chatgpt' as const }];
  assert.equal((await selectCodexHost(bundles, [app], version))?.source, 'chatgpt');
  assert.deepEqual(checked.splice(0), [app]);
  assert.equal((await selectCodexHost(bundles, ['/tmp/Other.app/Contents/MacOS/codex'], version))?.source, 'cli');
  assert.deepEqual(checked.splice(0), ['codex']);
  const absent = Object.assign(new Error('missing'), { code: 'ENOENT' });
  assert.equal((await selectCodexHost(bundles, [], async file => {
    if (file === 'codex') throw absent;
    return version(file);
  }))?.executable, app);
  assert.equal((await selectCodexHost(bundles, [app], async file => {
    if (file === app) throw absent;
    return version(file);
  }))?.source, 'cli');
  assert.equal(await selectCodexHost([], [], async () => { throw absent; }), undefined);
  await assert.rejects(selectCodexHost([], [], async () => { throw new Error('broken CLI'); }), /broken CLI/);
});

test('one ChatGPT card and the native trust inventory use the same bundled Codex even without PATH', async t => {
  const home = await mkdtemp(join(tmpdir(), 'pm-codex-host-'));
  t.after(() => rm(home, { recursive: true, force: true }));
  const executable = join(home, 'Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex');
  await mkdir(dirname(executable), { recursive: true });
  await writeFile(executable, `#!/bin/sh
if [ "$1" = "--version" ]; then echo "codex-cli 0.180.0-alpha.5.1"; exit; fi
[ "$1" = app-server ] || exit 1
read -r init
echo '{"id":1,"result":{}}'
read -r initialized
read -r list
echo '{"id":2,"result":{"data":[{"cwd":"bundled","hooks":[]}]}}'
`, { mode: 0o755 });
  const previous = process.env.PATH;
  process.env.PATH = home;
  t.after(() => { process.env.PATH = previous; });
  const resolve = codexHost.resolve;
  t.mock.method(codexHost, 'resolve', () => resolve(home, 'darwin'));
  const agents = (await listAgents({ home, defaultsOnly: true })).filter(item => item.id === 'codex-cli');
  assert.equal(agents.length, 1);
  assert.equal(agents[0]?.codexHost, 'chatgpt');
  assert.equal(agents[0]?.version, 'codex-cli 0.180.0-alpha.5.1');
  assert.equal(agents[0]?.detected, true);
  assert.equal(agents[0]?.installed, false);
  assert.equal(agents[0]?.support, 'unverified');
  const result = await codexAuthorization.inventory(join(home, '.codex'), home);
  assert.equal(result.data[0]?.cwd, 'bundled');
});
