import test from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { execFileSync, spawn, spawnSync } from 'node:child_process';
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { mkdtemp, readdir, rm, stat, utimes, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';
import { DatabaseSync } from 'node:sqlite';
import { stageCapture } from '../../src/adapters/_shared/capture-inbox.ts';
import { configureAgent, PluginService } from '../helpers/configured-service.ts';
import type { Worker } from 'node:worker_threads';

const main = fileURLToPath(new URL('../../src/runtime/main.ts', import.meta.url));
const serviceModule = new URL('../../src/server/service.ts', import.meta.url).href;
async function fixture(t: test.TestContext) {
    const home = await mkdtemp(join(tmpdir(), 'pm-shutdown-'));
    t.after(() => rm(home, { recursive: true, force: true }));
    const env = { HOME: home, PATH: process.env.PATH, CODEX_HOME: join(home, '.codex'), MEMOS_PM_DATA_DIR: home };
    const start = (args: string[]) => {
        const child = spawn(process.execPath, args, { env, cwd: home });
        const exited = once(child, 'exit');
        t.after(async () => {
            if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
            await exited;
        });
        return { child, exited };
    };
    return { home, start };
}

test('Codex requests share listeners and shutdown waits for the reader exit', async t => {
    const { home } = await fixture(t);
    const service = new PluginService(home, { codexRoots: [join(home, 'sessions')] });
    t.after(() => service.stop());
    const calls = Array.from({ length: 16 }, () => service.codex.titles());
    const reader = (service.codex as unknown as { reader: Worker }).reader;
    const counts = ['message', 'error', 'exit'].map(name => reader.listenerCount(name));
    const replies = await Promise.all(calls);
    assert.ok(replies.every(reply => reply instanceof Map));
    await service.stop(Promise.resolve(), true);
    assert.equal(reader.threadId, -1, 'stop resolved before Worker exit');
    assert.ok(counts.every(count => count <= 2), 'each in-flight request attached listeners');
});

test('a busy native reader cannot outlive the shutdown deadline or lose ownership early', { timeout: 15000 }, async t => {
    const { home, start } = await fixture(t);
    const preload = join(home, 'busy.mjs');
    // Block in a native SQLite call that Worker.terminate() cannot interrupt. Scale only shutdown timers.
    await writeFile(preload, `
        import { PluginService } from ${JSON.stringify(serviceModule)};
        import { Worker } from 'node:worker_threads';
        import { DatabaseSync } from 'node:sqlite';
        const timer = globalThis.setTimeout;
        PluginService.prototype.start = function () {
            const db = new DatabaseSync('busy.sqlite');
            db.exec('CREATE TABLE t(id); BEGIN EXCLUSIVE');
            this.codex.reader = new Worker(\`
                const db = new (require('node:sqlite').DatabaseSync)('busy.sqlite');
                db.exec('PRAGMA busy_timeout=10000');
                require('node:worker_threads').parentPort.postMessage('started');
                db.prepare('SELECT * FROM t').all();
            \`, { eval: true, execArgv: [] });
            this.codex.reader.once('message', () => timer(() => {
                globalThis.setTimeout = (fn, ms, ...args) => timer(fn, [30000, 5000, 35000].includes(ms) ? ms / 25 : ms, ...args);
                process.stdout.write('busy-ready\\n');
            }, 100));
            this.busy = db;
        };
    `);
    const { child, exited } = start(['--import', preload, main]);
    let output = '', errors = '';
    child.stdout.on('data', data => output += data);
    child.stderr.on('data', data => errors += data);
    for (let i = 0; i < 200 && !output.includes('busy-ready') && child.exitCode === null; i++) await delay(25);
    assert.match(output, /busy-ready/, errors);
    child.kill('SIGTERM');
    await delay(350);
    assert.equal(child.exitCode, null);
    assert.equal(Number(readFileSync(join(home, 'service.lock'), 'utf8')), child.pid);
    assert.equal(JSON.parse(readFileSync(join(home, 'service.json'), 'utf8')).pid, child.pid);
    const result = await Promise.race([exited, delay(4000, 'timeout', { ref: false })]);
    assert.deepEqual(result, [null, 'SIGKILL'], errors);
    assert.match(errors, /shutdown.*deadline/i);
    // A hard stop leaves stale records. The next process must reclaim only dead owners.
    const next = start([main]);
    await once(next.child.stdout, 'data');
    assert.equal(Number(readFileSync(join(home, 'service.lock'), 'utf8')), next.child.pid);
    next.child.kill('SIGTERM');
    assert.deepEqual(await next.exited, [0, null]);
    assert.ok(!existsSync(join(home, 'service.lock')) && !existsSync(join(home, 'service.json')));
});

test('an active deployment reset blocks direct and managed starts before database creation', { timeout: 10000 }, async t => {
    const { home, start } = await fixture(t);
    await writeFile(join(home, 'pm-tool-reset.lock'), String(process.pid));
    for (const args of [[main], [join(main, '../manage.ts'), 'ensure']]) {
        const { child, exited } = start(args);
        let errors = '';
        child.stderr.on('data', data => errors += data);
        const result = await Promise.race([exited, delay(3000, 'timeout', { ref: false })]);
        assert.deepEqual(result, [1, null], errors);
        assert.match(errors, /清理|reset/i);
        for (const name of ['memory.sqlite', 'service.startup.lock', 'service.lock', 'service.json']) assert.ok(!existsSync(join(home, name)));
    }
});

test('a hook pointing at a named pipe cannot block the Codex reader', { skip: process.platform === 'win32' }, async t => {
    const { home, start } = await fixture(t);
    const pipe = join(home, 'rollout-pipe.jsonl');
    const script = `
        import { execFileSync } from 'node:child_process';
        import { PluginService } from ${JSON.stringify(serviceModule)};
        const pipe = ${JSON.stringify(pipe)};
        execFileSync('mkfifo', [pipe]);
        const service = new PluginService(process.cwd(), {home: process.cwd(), codexRoots: []});
        const active = await service.codex.activation({agentType: 'codex-cli', cwd: process.cwd(),
            nativeSessionId: 'pipe', raw: {transcript_path: pipe}});
        await service.stop(Promise.resolve(), true);
        if (active) process.exitCode = 1;
    `;
    const file = join(home, 'pipe.mjs');
    await writeFile(file, script);
    const { exited } = start([file]);
    assert.deepEqual(await Promise.race([exited, delay(4000, 'timeout', {ref: false})]), [0, null]);
});

test('old incomplete reset records cannot block startup forever or be deleted by a reader', { timeout: 15000 }, async t => {
    const { home, start } = await fixture(t);
    const lock = join(home, 'pm-tool-reset.lock');
    const old = new Date(Date.now() - 60_000);
    for (const text of ['', 'broken', '99999999']) {
        await writeFile(lock, text);
        await utimes(lock, old, old);
        const { child, exited } = start([main]);
        assert.equal(await Promise.race([once(child.stdout, 'data').then(() => true), exited.then(() => false)]), true);
        child.kill('SIGTERM');
        assert.deepEqual(await exited, [0, null]);
        assert.equal(readFileSync(lock, 'utf8'), text);
    }
    await writeFile(lock, '');
    assert.deepEqual(await Promise.race([start([main]).exited, delay(3000, 'timeout', { ref: false })]), [1, null]);
});

test('an unreaped exited service does not prevent a cold restart', { skip: process.platform === 'win32' }, async t => {
    const { home } = await fixture(t);
    // Keep this parent blocked, so its exited child remains visible to kill(pid, 0).
    const dead = spawn(process.execPath, ['-e', ''], { stdio: 'ignore' });
    const done = once(dead, 'exit');
    const env = { HOME: home, MEMOS_PM_DATA_DIR: home, PATH: process.env.PATH, CODEX_HOME: join(home, '.codex') };
    const lock = join(home, 'service.lock');
    try {
        for (let i = 0; i < 100; i++) {
            if (execFileSync('ps', ['-p', String(dead.pid), '-o', 'stat='], {encoding:'utf8'}).trim().startsWith('Z')) break;
            Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 20);
        }
        process.kill(dead.pid!, 0);
        writeFileSync(lock, String(dead.pid));
        const managed = spawnSync(process.execPath, [join(main, '../manage.ts'), 'ensure'], { env, cwd: home, encoding: 'utf8', timeout: 15000 });
        assert.equal(managed.status, 0, managed.stderr);
        const { pid } = JSON.parse(managed.stdout);
        assert.notEqual(pid, dead.pid);
        assert.equal(Number(readFileSync(lock, 'utf8')), pid);
    } finally {
        await done;
        if (existsSync(join(home, 'service.json'))) {
            const { pid } = JSON.parse(readFileSync(join(home, 'service.json'), 'utf8'));
            if (pid !== dead.pid && pid > 1) process.kill(pid, 'SIGTERM');
            for (let i = 0; i < 100 && existsSync(lock); i++) await delay(25);
        }
    }
});

test('draining freezes background dispatch before waiting for a registered tail', {timeout:12000}, async t => {
    const {home, start} = await fixture(t);
    const preload = join(home,'drain.mjs');
    await writeFile(preload, `
        import {PluginService} from ${JSON.stringify(serviceModule)};
        import {appendFileSync} from 'node:fs';
        const start = PluginService.prototype.start;
        PluginService.prototype.start = function () {
            let draining = false;
            const record = label => { if (draining) appendFileSync('dispatched', label + '\\n'); };
            this.claude.flush = async () => record('capture');
            this.uploadDue = async () => record('upload');
            this.event = async () => ({captured:true});
            start.call(this);
            process.once('SIGTERM', () => {
                draining = true;
                this.store.onUploadQueued();
            });
        };
    `);
    const {child,exited} = start(['--import',preload,main]);
    await once(child.stdout, 'data');
    const {url} = JSON.parse(readFileSync(join(home,'service.json'),'utf8'));
    const bytes = 2 * 1024 ** 2;
    const id = crypto.randomUUID();
    const post = (tail: boolean) => fetch(url + '/api/events', {method:'POST', headers:{
        'Content-Type':'application/octet-stream','x-memos-api-version':'18','x-memos-transfer':id,
        'Content-Range':'bytes '+(tail ? bytes+'-'+(bytes+1) : '0-'+(bytes-1))+'/'+(bytes+2)
    }, body:tail?'{}':' '.repeat(bytes)});
    const first = await post(false);
    assert.equal(first.status, 202);
    assert.deepEqual(await first.json(),{offset:bytes});
    child.kill('SIGTERM');
    await t.waitFor(async () => assert.equal((await (await fetch(url+'/api/health')).json() as {state:string}).state,'draining'));
    await delay(1150);
    const last = await post(true);
    assert.equal(last.status,200);
    assert.deepEqual(await last.json(),{captured:true});
    assert.deepEqual(await exited, [0,null]);
    const log = join(home, 'dispatched');
    assert.equal(existsSync(log) ? readFileSync(log,'utf8') : '', '');
});

for (const source of ['http', 'inbox']) {
    test('SQLite write lock preserves ' + source + ' capture and service availability', { timeout: 15000 }, async t => {
        const { home, start } = await fixture(t);
        configureAgent(home, 'pi');
        const { child, exited } = start([main]);
        let errors = '';
        child.stderr.on('data', data => errors += data);
        await once(child.stdout, 'data');
        const { url } = JSON.parse(readFileSync(join(home, 'service.json'), 'utf8'));
        const chat_time = new Date().toISOString();
        const event = {
            agentType: 'pi', event: 'turn-start' as const, cwd: home, nativeSessionId: 'session', nativeTurnId: 'turn',
            raw: { createdAt: chat_time },
            records: [{ nativeTurnId: 'turn', sourceId: 'u', raw: {}, message: { role: 'user' as const, content: 'test', chat_time } }],
        };
        const post = () => fetch(url + '/api/events', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(event),
        });
        // Wait for the service to finish startup before adding a competing writer.
        assert.equal((await fetch(url + '/api/health')).status, 200);
        const writer = new DatabaseSync(join(home, 'memory.sqlite'));
        t.after(() => writer.close());
        writer.exec('BEGIN IMMEDIATE');
        const old = new Date(Date.now() - 60_000);
        let receipt: string;
        if (source === 'http') {
            const response = await post();
            assert.equal(response.status, 503);
            assert.ok(response.headers.has('Retry-After'));
            const body = await response.json() as { code: string; captured?: boolean };
            assert.equal(body.code, 'SQLITE_BUSY');
            assert.ok(!body.captured);
        } else {
            assert.ok(await stageCapture(event, home, home));
            const inbox = join(home, 'capture-inbox');
            receipt = join(inbox, (await readdir(inbox))[0]!);
            await utimes(receipt, old, old);
            // A failed recovery must leave the receipt in place with a fresh cooldown.
            await t.waitFor(async () => assert.ok(child.exitCode !== null || (await stat(receipt)).mtimeMs > old.getTime() + 1000), { timeout: 5000 });
        }
        assert.equal(child.exitCode, null, errors);
        assert.equal((await fetch(url + '/api/health')).status, 200);
        assert.equal(writer.prepare('SELECT count(*) n FROM traces').get()!.n, 0);
        writer.exec('ROLLBACK');
        if (source === 'http') {
            assert.equal((await post()).status, 200);
        } else {
            await utimes(receipt!, old, old);
            await t.waitFor(() => assert.ok(!existsSync(receipt!)), { timeout: 5000 });
        }
        assert.deepEqual(writer.prepare("SELECT json_extract(message,'$.chat_time') AS time FROM traces").all().map(row => row.time), [chat_time]);
        child.kill('SIGTERM');
        assert.deepEqual(await exited, [0, null], errors);
    });
}
