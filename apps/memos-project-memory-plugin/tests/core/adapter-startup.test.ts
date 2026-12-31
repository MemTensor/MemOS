import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { mkdtemp, mkdir, readdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { installAdapter, uninstallAdapter } from '../../src/adapters/installer.ts';

const entry = (name: string) => fileURLToPath(new URL('../../src/' + name + '.ts', import.meta.url));

async function fixture(t: test.TestContext) {
    const home = await mkdtemp(join(tmpdir(), 'pm-adapter-start-'));
    const data = join(home, 'custom-data'), manifests = join(home, '.memos-project-memory/adapters');
    const env = { HOME: home, CODEX_HOME: join(home, '.codex'), PATH: process.env.PATH, MEMOS_PM_DATA_DIR: data };
    const endpoint = join(data, 'service.json'), lock = join(data, 'service.lock');
    const pid = () => {
        const owner = JSON.parse(readFileSync(endpoint, 'utf8')).pid;
        assert.ok(Number.isSafeInteger(owner) && owner > 1);
        assert.equal(Number(readFileSync(lock, 'utf8')), owner);
        return owner as number;
    };
    async function stop() {
        if (!existsSync(endpoint)) return;
        try { process.kill(pid(), 'SIGTERM'); }
        catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ESRCH') throw error; }
        for (let i = 0; i < 150 && existsSync(lock); i++) await delay(20);
    }
    t.after(async () => { try { await stop(); } finally { await rm(home, { recursive: true, force: true }); } });
    function hook(agent = 'codex-cli', event = 'SessionEnd') {
        const result = spawnSync(process.execPath, [entry('adapters/' + agent + '/index'), event], {
            cwd: home, env, encoding: 'utf8', timeout: 15000,
            input: JSON.stringify({ session_id: 'local-test', cwd: home, hook_event_name: event,
                turn_id: 'turn', tool_name: 'Bash', tool_use_id: 'call', tool_input: { command: 'memos search test' } }),
        });
        assert.equal(result.status, 0, result.stderr);
        return result;
    }
    return { home, data, env, manifests, endpoint, hook, pid, stop, options: { home, cwd: home } };
}

test('upgrading a legacy Codex installation keeps its capture start across repeated upgrades', async t => {
    const f = await fixture(t);
    await installAdapter('codex-cli', f.options);
    const file = join(f.manifests, 'codex-cli.json');
    const manifest = JSON.parse(readFileSync(file, 'utf8'));
    delete manifest.installedAt;
    await writeFile(file, JSON.stringify(manifest));
    const { captureInstallation } = await import('../../src/adapters/_shared/installation.ts');
    const start = captureInstallation('codex-cli', f.home)!.installedAt;
    for (let i = 0; i < 2; i++) {
        await installAdapter('codex-cli', f.options);
        assert.equal(captureInstallation('codex-cli', f.home)!.installedAt, start);
    }
});

test('a registered SessionEnd recovers a crashed runtime using the Agent home, even with a custom data directory', async t => {
    const f = await fixture(t);
    await installAdapter('codex-cli', f.options);
    f.hook();
    const original = f.pid();
    process.kill(original, 'SIGKILL');
    for (let i = 0; i < 150; i++) {
        try { process.kill(original, 0); } catch { break; }
        await delay(20);
    }
    f.hook();
    assert.notEqual(f.pid(), original);
});

test('cached hooks cannot start a service after uninstall, including tool hooks and when another Agent remains installed', async t => {
    const f = await fixture(t);
    await installAdapter('codex-cli', f.options);
    await installAdapter('claude-code', f.options);
    await uninstallAdapter('codex-cli', f.options);
    for (const event of ['SessionEnd', 'SessionStart', 'PreToolUse', 'UserPromptSubmit']) {
        const result = f.hook('codex-cli', event);
        assert.equal(existsSync(f.data), false, event);
        assert.equal(result.stderr + result.stdout, '');
    }
    f.hook('claude-code');
    assert.ok(f.pid());
    await f.stop();
    await installAdapter('codex-cli', f.options);
    f.hook();
    assert.ok(f.pid());
});

test('removed, disabled or invalid installation records cannot authorize an old hook', async t => {
    const f = await fixture(t);
    await mkdir(f.manifests, { recursive: true });
    for (const raw of [undefined, '{"installed":false}', '{}', '[]', '{']) {
        if (raw) await writeFile(join(f.manifests, 'codex-cli.json'), raw);
        f.hook();
        assert.equal(existsSync(f.data), false, String(raw));
    }
});

test('a manager delayed until after uninstall must recheck the originating Agent before creating a database', async t => {
    const f = await fixture(t);
    await installAdapter('codex-cli', f.options);
    await uninstallAdapter('codex-cli', f.options);
    const result = spawnSync(process.execPath, [entry('runtime/manage'), 'ensure', 'codex-cli'], {
        env: f.env, cwd: f.home, encoding: 'utf8', timeout: 15000,
    });
    assert.equal(result.status, 1);
    assert.match(result.stderr, /not installed/);
    assert.deepEqual(await readdir(f.data), []);
});

test('the in-process hook entry cannot revive a removed integration', async t => {
    const f = await fixture(t);
    const hooks = new URL('../../src/adapters/_shared/hooks.ts', import.meta.url).href;
    const script = `import { processHook } from ${JSON.stringify(hooks)};
        await processHook('codex-cli', {session_id:'old', cwd:process.cwd(), hook_event_name:'SessionEnd'});`;
    const result = spawnSync(process.execPath, ['--input-type=module', '-e', script], {
        env: f.env, cwd: f.home, encoding: 'utf8', timeout: 15000,
    });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(existsSync(f.data), false);
});

test('a resident native extension rechecks installation on each session callback', async t => {
    const f = await fixture(t);
    const bridge = new URL('../../src/adapters/opencode-v1/extension/bridge.ts', import.meta.url).href;
    const installer = new URL('../../src/adapters/installer.ts', import.meta.url).href;
    const script = `
        import { Bridge } from ${JSON.stringify(bridge)};
        import { installAdapter, uninstallAdapter } from ${JSON.stringify(installer)};
        import { existsSync } from 'node:fs';
        import assert from 'node:assert/strict';
        const options = {home:process.cwd(), cwd:process.cwd()};
        await installAdapter('pi', options);
        const bridge = new Bridge('pi', process.cwd());
        await uninstallAdapter('pi', options);
        await bridge.dispatch('old', 'session-end');
        assert.equal(existsSync(process.env.MEMOS_PM_DATA_DIR), false);
        await installAdapter('pi', options);
        await bridge.start('new');
    `;
    const result = spawnSync(process.execPath, ['--input-type=module', '-e', script], {
        env: f.env, cwd: f.home, encoding: 'utf8', timeout: 15000,
    });
    assert.equal(result.status, 0, result.stderr);
    assert.ok(f.pid());
});
