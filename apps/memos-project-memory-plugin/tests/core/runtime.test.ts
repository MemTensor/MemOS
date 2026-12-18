import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, readFileSync, existsSync, rmSync, chmodSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawn, execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { Store } from '../helpers/configured-service.ts';
import { LOCAL_API_VERSION, currentRuntimeRevision } from '../../src/runtime/revision.ts';
import { mkdtemp, mkdir, writeFile, readFile, rm, readdir, symlink } from 'node:fs/promises';

// runtime
{
  const run = promisify(execFile);
  const client = fileURLToPath(new URL('../../src/adapters/_shared/client.ts', import.meta.url));
  const pause = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));
  async function waitFor<T>(read: () => T | undefined, message: string): Promise<T> {
    for (let i = 0; i < 150; i++) { const value = read(); if (value !== undefined) return value; await pause(100); }
    throw new Error(message);
  }
  async function ensure(directory: string, override?: string, parallel = false) {
    const script = `import {ensureService} from ${JSON.stringify(client)}; console.log(JSON.stringify(await ${parallel ? 'Promise.all([ensureService(),ensureService(),ensureService()])' : 'ensureService()'}));`;
    const result = await run(process.execPath, ['--input-type=module', '-e', script], { env: { ...process.env, MEMOS_PM_DATA_DIR: directory, ...(override ? { MEMOS_PM_URL: override } : { MEMOS_PM_URL: '' }) }, timeout: 20000 });
    return JSON.parse(result.stdout.trim());
  }
  async function legacy(directory: string, revision?: string, interruptConcurrentHealth = false, healthDelay = 0) {
    const script = join(directory, 'legacy.mjs');
    writeFileSync(script, `
import {createServer} from 'node:http';
import {writeFileSync,unlinkSync,existsSync} from 'node:fs';
const directory=${JSON.stringify(directory)};
let healthRequests=0;
const server=createServer((req,res)=>{writeFileSync(directory+'/health-count',String(++healthRequests));res.setHeader('Content-Type','application/json');const respond=()=>res.end(JSON.stringify({ok:true,service:'memos-project-memory-plugin',${revision ? `apiVersion:${LOCAL_API_VERSION},runtimeRevision:${JSON.stringify(revision)},` : ''}pid:process.pid}));${interruptConcurrentHealth ? 'if(++healthRequests===1)setTimeout(respond,200);' : `setTimeout(respond,${healthDelay});`}});
server.listen(0,'127.0.0.1',()=>{const url='http://127.0.0.1:'+server.address().port;writeFileSync(directory+'/service.lock',String(process.pid));writeFileSync(directory+'/service.json',JSON.stringify({url,pid:process.pid}));});
process.on('SIGTERM',()=>{server.close(()=>{for(const file of ['service.lock','service.json'])if(existsSync(directory+'/'+file))unlinkSync(directory+'/'+file);process.exit(0);});${interruptConcurrentHealth ? 'server.closeAllConnections();' : ''}});
`);
    const child = spawn(process.execPath, [script], { stdio: 'ignore' });
    const endpoint = await waitFor(() => existsSync(join(directory, 'service.json')) ? JSON.parse(readFileSync(join(directory, 'service.json'), 'utf8')) as { url: string; pid: number } : undefined, 'legacy did not start');
    return { child, ...endpoint };
  }
  async function stop(directory: string) {
    const endpoint = join(directory, 'service.json');
    if (!existsSync(endpoint)) return;
    const { pid } = JSON.parse(readFileSync(endpoint, 'utf8'));
    try { process.kill(pid, 'SIGTERM'); } catch { }
    await waitFor(() => !existsSync(endpoint) ? true : undefined, 'service did not exit');
  }

  test('deploy only prints Codex status and logs other failures without blocking the Viewer', async t => {
    const directory = await mkdtemp(join(tmpdir(), 'pm-deploy-runtime-'));
    t.after(async () => { await stop(directory); await rm(directory, { recursive: true, force: true }); });
    const service = await legacy(directory, currentRuntimeRevision());
    const home = join(directory, 'home'), bin = join(directory, 'bin');
    await mkdir(bin);
    for (const name of ['codex', 'agent', 'dsh', 'agy', 'plutil']) {
      await writeFile(join(bin, name), name==='agent'?'#!/bin/sh\necho 2026.12.03-0abcdef\n':'#!/bin/sh\necho 1.0.0\n', { mode: 0o755 });
    }
    await mkdir(join(home, '.cursor'), { recursive: true });
    await mkdir(join(home, '.gemini/config'), { recursive: true });
    await writeFile(join(home, '.cursor/hooks.json'), '[');
    await writeFile(join(home, '.gemini/config/mcp_config.json'), '');
    const env = { HOME: home, PATH: bin, MEMOS_PM_DATA_DIR: directory };
    const deploy = fileURLToPath(new URL('../../src/runtime/deploy.ts', import.meta.url));
    const first = await run(process.execPath, [deploy], { env });
    assert.match(first.stdout, /^\[updated\] codex-cli: approval unverified.*\/hooks.*\n$/);
    assert.equal(first.stderr, '');
    assert.ok(existsSync(join(home, '.memos-project-memory/adapters/deepseek-harness.json')));
    const log = join(directory, 'service.log');
    const warnings = await readFile(log, 'utf8');
    assert.match(warnings, /cursor-cli.*SyntaxError/);
    assert.doesNotMatch(warnings, /antigravity-cli/);
    assert.doesNotMatch(warnings, /doubao-work.*MCP registration failed/);
    assert.equal(await ensure(directory), service.url);
    assert.equal(service.child.exitCode, null);

    const lock = join(home, '.memos-project-memory/adapters/install.lock');
    await writeFile(lock, 'other-installer');
    const locked = await run(process.execPath, [deploy], { env });
    assert.equal(locked.stdout + locked.stderr, '');
    assert.match(await readFile(log, 'utf8'), /Another MemOS installation/);
    assert.equal(await readFile(lock, 'utf8'), 'other-installer');
    await rm(log);
    await mkdir(log);
    const unwritable = await run(process.execPath, [deploy], { env });
    assert.equal(unwritable.stdout + unwritable.stderr, '');
    await assert.rejects(run(process.execPath, [deploy], { env: { ...env, MEMOS_PM_URL: service.url } }),
      { code: 1, stderr: /cannot be upgraded automatically/ });
  });

  test('ordinary clients reject incompatible services without replacing them', async t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-runtime-'));
    t.after(async () => { await stop(directory); rmSync(directory, { recursive: true, force: true }); });
    const store = new Store(join(directory, 'memory.sqlite'));
    const project = store.bindProject('Saved project', '/saved', 'saved-space', 'http://cloud', 'deepseek-harness'); store.close();
    const old = await legacy(directory);
    await assert.rejects(ensure(directory), /protocol|reload|deploy/i);
    const endpoint = JSON.parse(readFileSync(join(directory, 'service.json'), 'utf8'));
    assert.equal(endpoint.pid, old.pid);
    assert.equal((await fetch(old.url + '/api/health')).status, 200);
    const restored = new Store(join(directory, 'memory.sqlite'));
    assert.deepEqual(restored.binding(project.scopeId)?.spaceIds, ['saved-space']); restored.close();
  });

  test('a resident client reuses a compatible service with a different build, including concurrent and readonly calls', async t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-runtime-'));
    t.after(async () => { await stop(directory); rmSync(directory, { recursive: true, force: true }); });
    const old = await legacy(directory, 'a-newer-build');
    const [urls, concurrent] = await Promise.all([ensure(directory, undefined, true), ensure(directory)]);
    assert.deepEqual(urls, [old.url, old.url, old.url]); assert.equal(concurrent, old.url);
    // Sandboxed agents may read the endpoint and use loopback HTTP without writing service locks.
    chmodSync(directory, 0o500);
    try { assert.equal(await ensure(directory), old.url); }
    finally { chmodSync(directory, 0o700); }
    assert.equal(JSON.parse(readFileSync(join(directory, 'service.json'), 'utf8')).pid, old.pid);
  });

  test('a failed resident client backs off repeated events without probing or restarting again', async t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-runtime-'));
    t.after(async () => { await stop(directory); rmSync(directory, { recursive: true, force: true }); });
    const old = await legacy(directory);
    const script = `import {ensureService} from ${JSON.stringify(client)}; for(let i=0;i<3;i++){try{await ensureService()}catch{console.log('rejected')}}`;
    const result = await run(process.execPath, ['--input-type=module', '-e', script], { env: { ...process.env, MEMOS_PM_DATA_DIR: directory, MEMOS_PM_URL: '' } });
    assert.equal(result.stdout.trim().split('\n').length, 3);
    assert.equal(readFileSync(join(directory, 'health-count'), 'utf8'), '1');
    assert.equal(JSON.parse(readFileSync(join(directory, 'service.json'), 'utf8')).pid, old.pid);
  });

  test('a slow healthy service is not restarted after a health timeout', async t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-runtime-'));
    t.after(async () => { await stop(directory); rmSync(directory, { recursive: true, force: true }); });
    const old = await legacy(directory, 'slow-build', false, 2300);
    assert.equal(await ensure(directory), old.url);
    assert.equal(JSON.parse(readFileSync(join(directory, 'service.json'), 'utf8')).pid, old.pid);
  });
}

// build
{
  const run = promisify(execFile);
  const script = fileURLToPath(new URL('../../scripts/build.mjs', import.meta.url));
  async function fixture(t: { after: (callback: () => Promise<void>) => void }) {
    const root = await mkdtemp(join(tmpdir(), 'pm-build-'));
    t.after(() => rm(root, { recursive: true, force: true }));
    await mkdir(join(root, 'src/cli'), { recursive: true });
    await mkdir(join(root, 'src/runtime'), { recursive: true });
    await writeFile(join(root, 'src/cli/index.ts'), '#!/usr/bin/env node\nexport const cli: string = "current";\n');
    await writeFile(join(root, 'src/runtime/main.ts'), 'export const runtime: string = "current";\n');
    return root;
  }

  test('build removes deleted source outputs without following directory symlinks', async t => {
    const root = await fixture(t);
    await mkdir(join(root, 'src/legacy'), { recursive: true });
    await writeFile(join(root, 'src/legacy/runner.ts'), 'export const legacy = true;\n');
    await run(process.execPath, [script], { cwd: root });
    assert.match(await readFile(join(root, 'dist/legacy/runner.js'), 'utf8'), /legacy/);
    await rm(join(root, 'src/legacy'), { recursive: true });
    await writeFile(join(root, 'dist/keep.txt'), 'unrelated data');
    await mkdir(join(root, 'outside'));
    await writeFile(join(root, 'outside/external.js'), 'must survive');
    await symlink(join(root, 'outside'), join(root, 'dist/linked'), 'dir');
    await run(process.execPath, [script], { cwd: root });
    await assert.rejects(readFile(join(root, 'dist/legacy/runner.js')), { code: 'ENOENT' });
    assert.equal(await readFile(join(root, 'outside/external.js'), 'utf8'), 'must survive');
    assert.equal(await readFile(join(root, 'dist/keep.txt'), 'utf8'), 'unrelated data');
    const pointer = JSON.parse(await readFile(join(root, 'dist/current.json'), 'utf8'));
    assert.match(await readFile(join(root, 'dist/releases', pointer.current, 'dist/runtime/main.js'), 'utf8'), /current/);
    assert.ok(!(await readdir(root)).some(name => name.startsWith('.dist-build-')));
  });

  test('unchanged builds preserve release identity and assets participate in the release hash', async t => {
    const root = await fixture(t);
    await mkdir(join(root, 'viewer'));
    await writeFile(join(root, 'viewer/app.js'), 'export const version = 1;');
    await run(process.execPath, [script], { cwd: root });
    const first = await readFile(join(root, 'dist/current.json'), 'utf8');
    await run(process.execPath, [script], { cwd: root });
    assert.equal(await readFile(join(root, 'dist/current.json'), 'utf8'), first);
    await writeFile(join(root, 'viewer/app.js'), 'export const version = 2;');
    await run(process.execPath, [script], { cwd: root });
    const next = JSON.parse(await readFile(join(root, 'dist/current.json'), 'utf8'));
    assert.notEqual(next.current, JSON.parse(first).current);
    assert.equal(next.previous, JSON.parse(first).current);
    assert.match(await readFile(join(root, 'dist/releases', next.previous, 'viewer/app.js'), 'utf8'), /version = 1/);
    const loaded = await run(process.execPath, ['--input-type=module', '-e', `console.log((await import(${JSON.stringify(new URL('file://' + join(root, 'dist/runtime/main.js')).href)})).runtime)`]);
    assert.equal(loaded.stdout.trim(), 'current');
  });

  test('npm pack includes only the current release and keeps the local rollback build', async t => {
    const root = await fixture(t);
    await writeFile(join(root, 'package.json'), await readFile(new URL('../../package.json', import.meta.url)));
    await symlink(new URL('../../scripts/', import.meta.url), join(root, 'scripts'), 'dir');
    await run(process.execPath, [script], { cwd: root });
    const first = JSON.parse(await readFile(join(root, 'dist/current.json'), 'utf8')).current;
    await writeFile(join(root, 'src/runtime/main.ts'), 'export const runtime = "next";\n');
    const { stdout } = await run('npm', ['pack', '--json'], { cwd: root });
    const { current, previous } = JSON.parse(await readFile(join(root, 'dist/current.json'), 'utf8'));
    assert.notEqual(current, first);
    assert.equal(previous, first);
    assert.ok(existsSync(join(root, 'dist/releases', first, 'dist/runtime/main.js')));
    const files: { path: string }[] = JSON.parse(stdout)[0].files;
    const releases = files.filter(file => file.path.startsWith('dist/releases/'));
    assert.ok(releases.some(file => file.path === `dist/releases/${current}/dist/runtime/main.js`));
    assert.ok(releases.every(file => file.path.startsWith(`dist/releases/${current}/`)));
  });

  test('failed transpilation preserves previous runtime and stale outputs', async t => {
    const root = await fixture(t);
    await run(process.execPath, [script], { cwd: root });
    const previous = await readFile(join(root, 'dist/runtime/main.js'), 'utf8');
    await writeFile(join(root, 'dist/legacy.js'), 'previous output');
    await writeFile(join(root, 'src/runtime/main.ts'), 'export const runtime = ;\n');
    await assert.rejects(run(process.execPath, [script], { cwd: root }));
    assert.equal(await readFile(join(root, 'dist/runtime/main.js'), 'utf8'), previous);
    assert.equal(await readFile(join(root, 'dist/legacy.js'), 'utf8'), 'previous output');
    assert.ok(!(await readdir(root)).some(name => name.startsWith('.dist-build-')));
  });
}
