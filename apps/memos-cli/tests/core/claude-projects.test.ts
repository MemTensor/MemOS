import assert from 'node:assert/strict';
import { syncBuiltinESMExports } from 'node:module';
import fs, { appendFile, mkdir, mkdtemp, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { ClaudeProjectHeaders } from '../../src/adapters/claude-code/projects.ts';
import { configureAgent, PluginService } from '../helpers/configured-service.ts';

test('Claude project discovery merges sources by directory, keeping legacy and bound directories', async t => {
    const home = await mkdtemp(join(tmpdir(), 'claude-projects-'));
    const service = new PluginService(join(home, 'plugin'), { home, codexRoots: [] });
    t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
    configureAgent(home, 'claude-code');
    const folder = join(home, '.claude/projects/bucket');
    await mkdir(join(folder, 'subagents'), { recursive: true });
    const log = (name: string, ...rows: unknown[]) => writeFile(join(folder, name + '.jsonl'), rows.map(row => JSON.stringify(row)).join('\n'));
    const cwd = join(home, 'shared');
    await mkdir(cwd);
    await log('a', { cwd, entrypoint: 'cli' });
    await log('b', { cwd, entrypoint: 'cli' });
    await log('c', { type: 'meta', text: 'x'.repeat(9000) }, { cwd, entrypoint: 'claude-desktop-3p' });
    await log('d', { cwd: '/other', entrypoint: 'sdk-cli', message: { entrypoint: 'cli' } });
    await log('e', { cwd: '/desktop' }, { clientPlatform: 'desktop_app', entrypoint: 'sdk-cli' });
    await log('f', { cwd: '/terminal', entrypoint: 'cli' }, { cwd: '/terminal', entrypoint: 'claude-desktop' });
    await log('g', { cwd: '/old' }, { text: 'x'.repeat(65536) }, { entrypoint: 'cli' });
    await log('subagents/skip', { cwd: '/skip', entrypoint: 'cli' });
    await log('agent-skipped', { cwd: '/skip', entrypoint: 'cli', isSidechain: true });
    await symlink(join(folder, 'subagents/skip.jsonl'), join(folder, 'link.jsonl'));
    service.store.bindProject('Shared', cwd, 'one', service.config.value.baseUrl, 'claude-code');
    service.store.bindProject('Legacy', '/registered', 'two', service.config.value.baseUrl, 'claude-code');
    const projects = await service.projects('claude-code');
    assert.deepEqual(projects.filter(p => p.root === cwd).map(p => [p.claudeSources, p.spaceIds]), [[['desktop', 'cli'], ['one']]]);
    assert.deepEqual(Object.fromEntries(projects.filter(p => p.root !== cwd).map(p => [p.root, p.claudeSources ?? []])), {
        '/other': [], '/old': [], '/registered': [], '/desktop': ['desktop'], '/terminal': ['cli'],
    });
    await rm(join(folder, 'c.jsonl'));
    await appendFile(join(folder, 'd.jsonl'), '\n{"entrypoint":"claude-desktop"}\n');
    const refreshed = await service.projects('claude-code', true);
    assert.deepEqual(refreshed.find(p => p.root === cwd)?.claudeSources, ['cli']);
    assert.deepEqual(refreshed.find(p => p.root === '/other')?.claudeSources, ['desktop']);
});

test('Claude refresh reads only changed headers and forgets removed sessions', async t => {
    const dir = await mkdtemp(join(tmpdir(), 'claude-headers-'));
    t.after(() => rm(dir, { recursive: true, force: true }));
    const cli = join(dir, 'cli.jsonl'), desktop = join(dir, 'desktop.jsonl');
    await writeFile(cli, '{"cwd":"/project","entrypoint":"cli"}\n');
    await writeFile(desktop, '{"cwd":"/project"}\n');
    const open = fs.open, reads: string[] = [];
    const mock = t.mock.method(fs, 'open', async (...args: Parameters<typeof open>) => {
        reads.push(String(args[0]));
        return open(...args);
    });
    syncBuiltinESMExports();
    t.after(() => { mock.mock.restore(); syncBuiltinESMExports(); });
    const index = new ClaudeProjectHeaders();
    const scan = async () => (await index.scan([cli, desktop]))[0]?.claudeSources;
    assert.deepEqual(await scan(), ['cli']);
    assert.equal(reads.length, 2);
    reads.length = 0;
    assert.deepEqual(await scan(), ['cli']);
    assert.deepEqual(reads, []);
    await appendFile(desktop, '{"clientPlatform":"desktop_app"}\n');
    assert.deepEqual(await scan(), ['desktop', 'cli']);
    assert.deepEqual(reads, [desktop]);
    await index.scan([cli]);
    await scan();
    assert.deepEqual(reads, [desktop, desktop]);
});
