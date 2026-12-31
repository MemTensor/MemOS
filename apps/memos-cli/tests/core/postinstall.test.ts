import test from 'node:test';
import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { copyFile, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';

test('only global npm installs deploy before opening the Viewer', async t => {
  const root = await mkdtemp(join(tmpdir(), 'plugin-install-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const metadata = JSON.parse(await readFile(new URL('../../package.json', import.meta.url), 'utf8'));
  assert.equal(metadata.scripts.postinstall, 'node scripts/postinstall.mjs');
  await mkdir(join(root, 'scripts'));
  const hook = join(root, 'scripts/postinstall.mjs');
  await copyFile(new URL('../../scripts/postinstall.mjs', import.meta.url), hook);
  const run = (overrides: NodeJS.ProcessEnv = {}) => promisify(execFile)(process.execPath, [hook], {
    cwd: root, env: { npm_config_global: 'true', npm_command: 'install', ...overrides }
  });
  // Source checkouts may not even have dist/ when npm ci runs.
  for (const env of [{npm_command: 'ci'}, {npm_command: 'link'}, {npm_config_global: undefined}, {CI: 'true'}]) {
    const result = await run(env);
    assert.equal(result.stdout + result.stderr, '');
  }
  await mkdir(join(root, 'dist/runtime'), { recursive: true });
  await writeFile(join(root, 'dist/runtime/deploy.js'), "console.log('deploy', process.argv[2]);");
  await writeFile(join(root, 'dist/runtime/open.js'), "console.log('viewer');");
  assert.equal((await run()).stdout.trim(), 'deploy --postinstall\nviewer');
  await writeFile(join(root, 'dist/runtime/deploy.js'), 'process.exitCode = 1;');
  const failed = await run();
  assert.doesNotMatch(failed.stdout, /viewer/);
  assert.match(failed.stderr, /memos doctor/);
});
