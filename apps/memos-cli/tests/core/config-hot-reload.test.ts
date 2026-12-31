import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const main = fileURLToPath(new URL('../../src/runtime/main.ts', import.meta.url));

test('the running server redirects real cloud requests after in-place and atomic config edits', { timeout: 30000 }, async t => {
    const home = await mkdtemp(join(tmpdir(), 'pm-config-reload-'));
    const data = join(home, 'data'), file = join(data, 'config.json');
    const env = { HOME: home, CODEX_HOME: join(home, '.codex'), MEMOS_PM_DATA_DIR: data, PATH: process.env.PATH };
    const requests: string[] = [];
    const cloud = async (name: string) => {
        const server = createServer((req, res) => {
            req.resume();
            requests.push(name + req.url);
            const data = req.url?.endsWith('/get/space') ? { space_id: 'fixture-space' } : [];
            res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ code: 0, data }));
        });
        server.listen(0, '127.0.0.1');
        await once(server, 'listening');
        t.after(() => { server.closeAllConnections(); server.close(); });
        const address = server.address();
        assert.ok(address && typeof address !== 'string');
        return `http://127.0.0.1:${address.port}/api/openmem/v1`;
    };
    const start = async () => {
        const child = spawn(process.execPath, [main], { env, cwd: home });
        const exited = once(child, 'exit');
        let errors = '';
        child.stderr.on('data', chunk => errors += chunk);
        t.after(async () => {
            if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
            await exited;
        });
        assert.equal(await Promise.race([once(child.stdout, 'data').then(() => true), exited.then(() => false)]), true, errors);
        const { url } = JSON.parse(await readFile(join(data, 'service.json'), 'utf8'));
        const api = async (path: string, body?: object, method = 'POST') => {
            const response = await fetch(url + '/api/' + path, body && {
                method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
            });
            assert.equal(response.status, 200);
            return await response.json() as Record<string, unknown>;
        };
        const check = async (baseUrl: string) => {
            await t.waitFor(async () => {
                const current = await api('config');
                assert.equal(current.baseUrl, baseUrl);
                assert.equal(current.connectionConfigured, !!baseUrl);
            }, { timeout: 4000 });
            assert.equal((await api('health')).pid, child.pid);
            const probe = await api('connection-test', { spaceId: 'fixture-space' });
            assert.equal(probe.verified, !!baseUrl);
            assert.equal(probe.baseUrl, baseUrl);
        };
        return { api, check, stop: async () => {
            child.kill('SIGTERM');
            assert.deepEqual(await exited, [0, null], errors);
        } };
    };
    t.after(() => rm(home, { recursive: true, force: true }));
    const a = await cloud('A'), b = await cloud('B');
    const server = await start();
    const saved = async () => JSON.parse(await readFile(file, 'utf8'));
    assert.equal((await saved()).baseUrl, '');
    await server.api('config', { apiKey: 'fixture-key' }, 'PUT');
    await server.check('');
    assert.equal(requests.length, 0);

    const edit = async (baseUrl: string, atomic = false) => {
        const target = atomic ? file + '.tmp' : file;
        await writeFile(target, JSON.stringify({ ...await saved(), baseUrl }));
        if (atomic) await rename(target, file);
        await server.check(baseUrl);
    };
    const probes = () => requests.filter(path => path.endsWith('/get/space'));
    const first = 'A/api/openmem/v1/get/space', second = 'B/api/openmem/v1/get/space';
    await edit(a);
    assert.deepEqual(probes(), [first]);
    await edit(b, true);
    assert.deepEqual(probes(), [first, second]);
    await edit('');
    assert.deepEqual(probes(), [first, second]);
    await edit(b);
    await server.stop();
    const restarted = await start();
    await restarted.check(b);
    assert.deepEqual(probes(), [first, second, second, second]);
    await restarted.api('config', { baseUrl: '' }, 'PUT');
    await restarted.check('');
    await restarted.api('admin', { command: 'config set', input: { key: 'platform.base_url', value: a } });
    await restarted.check(a);
    assert.equal((await saved()).baseUrl, a);
    assert.deepEqual(probes(), [first, second, second, second, first]);
    await restarted.stop();
});
