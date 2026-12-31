import assert from 'node:assert/strict';
import childProcess, { type ChildProcess, type ForkOptions } from 'node:child_process';
import { mkdtemp, writeFile, appendFile, rm } from 'node:fs/promises';
import { closeSync, existsSync, openSync, constants } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test, { type TestContext } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { pathToFileURL } from 'node:url';
import { CodexSearchReader } from '../../src/server/codex-search-reader.ts';
import { FileBusy } from '../../src/server/file-io.ts';

const time = '2026-12-10T12:00:00.000Z';
const row = (type: string, payload: object, timestamp = time) => JSON.stringify({ type, timestamp, payload }) + '\n';
const event = (type: string, turn_id: string) => row('event_msg', { type, turn_id }, turn_id === 'next' ? '2026-12-10T12:00:02.000Z' : time);
const busy = (code: string) => (error: unknown) => error instanceof FileBusy && error.code === code;
const signal = () => AbortSignal.timeout(6000);
async function until(condition: () => boolean) {
    const end = Date.now() + 6000;
    while (!condition()) {
        assert.ok(Date.now() < end, 'condition did not become true');
        await delay(10);
    }
}

async function setup(t: TestContext, blocked = 0, pausedProbe = false) {
    const root = await mkdtemp(join(tmpdir(), 'codex-lookup-'));
    const path = join(root, 'rollout-thread.jsonl');
    const directory = pausedProbe ? join(root, 'health') : root;
    if (pausedProbe) await writeFile(directory, '');
    const reader = new CodexSearchReader([root], directory);
    const children: ChildProcess[] = [];
    const replies = {started: 0, probes: 0};
    t.after(async () => {
        await reader.close();
        for (const child of children) assert.ok(child.exitCode !== null || child.signalCode !== null);
        await rm(root, { recursive: true, force: true });
    });
    await writeFile(path, row('session_meta', {id:'session', cwd:root, source:'vscode', thread_source:'user'}) + event('task_started', 'now'));
    const pipe = join(root, 'pipe'), started = join(root, 'started'), probe = join(root, 'probe');
    const preload = join(root, 'preload.mjs');
    const resumed = join(root, 'resumed'), another = join(root, 'rollout-other.jsonl');
    if (blocked || pausedProbe) {
        childProcess.execFileSync('mkfifo', [pipe]);
        if (pausedProbe) await writeFile(another, row('session_meta', {id:'another', cwd:root, source:'cli'}));
        // Occupy only the first fork's libuv slots, outside the production IPC interface.
        await writeFile(preload, `
            import fs from 'node:fs/promises';
            import { writeFileSync } from 'node:fs';
            import { syncBuiltinESMExports } from 'node:module';
            const original = fs.stat;
            let injected = false, probes = 0, scans = 0;
            const pause = ${pausedProbe};
            const isSource = path => path === ${JSON.stringify(path)} || path === ${JSON.stringify(another)};
            fs.stat = async (path, ...args) => {
                if (pause && path === ${JSON.stringify(directory)} && ++probes > 1) {
                    writeFileSync(${JSON.stringify(probe)}, '');
                    await new Promise(() => {});
                }
                if (pause && ${blocked} && isSource(path) && ++scans === 2) {
                    writeFileSync(${JSON.stringify(resumed)}, '');
                    await new Promise(() => {});
                }
                if (${blocked} && isSource(path) && !injected) {
                    injected = true;
                    const handles = Array.from({length:${blocked}}, () => fs.open(${JSON.stringify(pipe)}, 'r'));
                    writeFileSync(${JSON.stringify(started)}, '');
                    for (const handle of await Promise.all(handles)) await handle.close();
                }
                const result = await original(path, ...args);
                if (!pause && injected && path === ${JSON.stringify(root)}) writeFileSync(${JSON.stringify(probe)}, '');
                return result;
            };
            syncBuiltinESMExports();
        `);
    }
    const fork = childProcess.fork;
    t.mock.method(childProcess, 'fork', (entry: URL, args: string[], options: ForkOptions) => {
        const inject = (blocked || pausedProbe) && !children.length;
        const child = fork(entry, args, inject ? { ...options, env: { ...options.env, UV_THREADPOOL_SIZE:'2' },
            execArgv: ['--import', pathToFileURL(preload).href] } : options);
        child.on('message', (reply: {started?: boolean; probe?: boolean}) => {
            if (reply.started) replies.started++;
            if (reply.probe) replies.probes++;
        });
        children.push(child);
        return child;
    });
    return { root, reader, path, pipe, started, children, probe, resumed, replies };
}

test('Codex search reads exact native identity in one reusable child and closes it', async t => {
    const { root, reader, path, children } = await setup(t);
    assert.equal(children.length, 0);
    assert.equal(await reader.sessionDirectory('session', signal()), root);
    assert.notEqual(children[0]?.pid, process.pid);
    assert.deepEqual(await reader.toolTurn('session','now',signal()), {cwd:root,startedAt:time});
    assert.equal(await reader.initializationStart('session','now',signal()),time);
    assert.equal(await reader.toolTurn('other','now',signal()),undefined);
    await appendFile(path, event('task_complete','now') + event('task_started','next'));
    assert.equal(await reader.toolTurn('session','now',signal()),undefined);
    assert.ok(await reader.toolTurn('session','next',signal()));
    assert.equal(children.length, 1);
    await reader.close();
    await assert.rejects(reader.sessionDirectory('session',signal()), busy('IO_BUSY'));
    reader.tick();
    assert.equal(children.length, 1);
});

test('one slow read and a cancelled queued request leave the process and its actual slot intact',
    { skip:process.platform === 'win32' }, async t => {
        const { reader, pipe, started, children, probe, replies } = await setup(t, 1);
        let now = 1;
        t.mock.method(performance, 'now', () => now);
        const slow = new AbortController();
        const request = reader.toolTurn('session','now',slow.signal);
        await until(() => existsSync(started));
        slow.abort();
        await assert.rejects(request, busy('IO_BUSY'));
        await assert.rejects(reader.sessionDirectory('session',AbortSignal.timeout(30)), busy('IO_BUSY'));
        now += 6000;
        reader.tick();
        await until(() => existsSync(probe) && replies.probes === 2);
        now += 11000;
        reader.tick();
        await until(() => replies.probes === 3);
        reader.tick();
        assert.equal(children.length, 1);
        assert.equal(children[0]!.killed, false);
        closeSync(openSync(pipe, constants.O_WRONLY | constants.O_NONBLOCK));
        assert.ok(await reader.toolTurn('session','now',signal()));
        assert.equal(replies.started, 2, 'the cancelled queued request must not be dispatched');
        assert.equal(children.length, 1);
    });

test('only an abandoned active read with a continuously blocked independent probe replaces its own process',
    { skip:process.platform === 'win32' }, async t => {
        const { reader, started, children, path, replies } = await setup(t, 2);
        let now = 1;
        t.mock.method(performance, 'now', () => now);
        const slow = new AbortController();
        const request = reader.toolTurn('session','now',slow.signal);
        await until(() => existsSync(started) && replies.started === 1);
        slow.abort();
        await assert.rejects(request, busy('IO_BUSY'));
        now += 6000;
        reader.tick();
        const waiting = reader.sessionDirectory('session',signal());
        now += 9999;
        reader.tick();
        assert.equal(children[0]!.killed, false);
        now++;
        reader.tick();
        await assert.rejects(waiting, busy('IO_STALLED'));
        await assert.rejects(reader.toolTurn('session','now',signal()), busy('IO_STALLED'));
        reader.tick();
        await until(() => children.length === 2);
        assert.ok(children[0]!.signalCode !== null || children[0]!.exitCode !== null);
        assert.notEqual(children[1]!.pid, children[0]!.pid);
        assert.ok(await reader.toolTurn('session','now',signal()));
        await appendFile(path, event('task_complete','now') + event('task_started','next'));
        assert.ok(await reader.toolTurn('session','next',signal()));
        assert.equal(children.length, 2);
    });

test('genuine progress resets the stalled read window and shutdown prevents replacement',
    { skip:process.platform === 'win32' }, async t => {
        const { reader, started, pipe, children, probe, resumed } = await setup(t, 1, true);
        let now = 1;
        t.mock.method(performance, 'now', () => now);
        const controller = new AbortController();
        const read = reader.toolTurn('session','now',controller.signal);
        await until(() => existsSync(started));
        controller.abort();
        await assert.rejects(read, busy('IO_BUSY'));
        now += 6000;
        reader.tick();
        await until(() => existsSync(probe));
        now += 9000;
        // Resume one file, then block the next, without unblocking the probe.
        await delay(300);
        let progress = false;
        children[0]!.on('message', (reply: {progress?: boolean}) => {
            if (reply.progress) progress = true;
        });
        closeSync(openSync(pipe, constants.O_WRONLY | constants.O_NONBLOCK));
        await until(() => existsSync(resumed));
        await until(() => progress);
        now += 1000;
        reader.tick();
        await assert.rejects(reader.sessionDirectory('session', signal()), busy('IO_STALLED'));
        assert.equal(children[0]!.killed, false);
        now += 8999;
        reader.tick();
        assert.equal(children[0]!.killed, false);
        now++;
        reader.tick();
        const closing = reader.close();
        assert.equal(reader.close(), closing);
        await closing;
        reader.tick();
        assert.equal(children.length, 1, 'close must win a race with recovery');
    });

test('a startup probe failure does not spawn a replacement loop and can recover on a later tick', async t => {
    const { reader, root, children } = await setup(t);
    const missing = join(root, 'missing');
    const other = new CodexSearchReader([root], missing);
    let now = 1;
    t.mock.method(performance, 'now', () => now);
    try {
        await assert.rejects(other.sessionDirectory('session', signal()), busy('IO_BUSY'));
        await assert.rejects(other.sessionDirectory('session', signal()), busy('IO_BUSY'));
        await writeFile(missing, '');
        now += 6000;
        other.tick();
        assert.equal(await other.sessionDirectory('session', signal()), root);
        assert.equal(children.length, 1);
    } finally {
        await other.close();
    }
    assert.equal(reader.close(), undefined);
});

test('an idle periodic probe cannot block dispatch before the stall threshold or replace an idle child',
    { skip:process.platform === 'win32' }, async t => {
        const { reader, probe, children, root } = await setup(t, 0, true);
        let now = 1;
        t.mock.method(performance, 'now', () => now);
        assert.equal(await reader.sessionDirectory('session', signal()), root);
        now += 6000;
        reader.tick();
        await until(() => existsSync(probe));
        now += 3000;
        assert.ok(await reader.toolTurn('session', 'now', signal()));
        now += 7000;
        reader.tick();
        await assert.rejects(reader.sessionDirectory('session', signal()), busy('IO_STALLED'));
        assert.equal(children[0]!.killed, false);
    });
