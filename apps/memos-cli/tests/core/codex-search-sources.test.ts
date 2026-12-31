import assert from 'node:assert/strict';
import fs, { appendFile, mkdtemp, rename, rm, writeFile } from 'node:fs/promises';
import { syncBuiltinESMExports } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test, { type TestContext } from 'node:test';
import { readCodexRollout } from '../../src/adapters/codex-cli/rollout.ts';
import { CodexSources, sourceHeader } from '../../src/server/codex-source.ts';

async function fixture(t: TestContext) {
    const root = await mkdtemp(join(tmpdir(), 'codex-source-'));
    t.after(() => rm(root, {recursive: true, force: true}));
    const path = join(root, 'rollout-live.jsonl'), other = join(root, 'rollout-other.jsonl');
    const row = (type: string, payload: unknown) => JSON.stringify({timestamp:'2026-12-11T12:00:00Z', type, payload}) + '\n';
    const rollout = (id: string, extra = '') => row('session_meta', {id, cwd:root, source:'cli', instructions:extra})
        + row('event_msg', {type:'task_started', turn_id:'now'});
    await writeFile(path, rollout('live'));
    return {root, path, other, rollout, sources:new CodexSources([root])};
}

test('a large session header and incremental reads report bytes before each file finishes', async t => {
    const { root, path, rollout } = await fixture(t);
    await writeFile(path, rollout('live', 'x'.repeat(2 * 1024 * 1024)));
    let progress = 0;
    const tick = () => { progress++; };
    assert.equal((await sourceHeader(path, tick))?.cwd, root);
    assert.ok(progress >= 33, 'every 64 KiB header read must reach the child progress throttle');
    const first = await readCodexRollout(path);
    await appendFile(path, '{}\n');
    progress = 0;
    await readCodexRollout(path, first.state, first.snapshot, tick);
    assert.ok(progress >= 5, 'prefix, tail, append and both updated fingerprints are successful reads');
});

test('deleted and invalidated sources release their full tool snapshots', async t => {
    const { sources, path, other, rollout } = await fixture(t);
    await writeFile(other, rollout('other'));
    assert.ok(await sources.toolTurn('live','now'));
    assert.ok(await sources.toolTurn('other','now'));
    assert.equal(sources['toolReaders'].size, 2);
    await rm(other);
    assert.equal(await sources.toolTurn('other','now'), undefined);
    assert.equal(sources['toolReaders'].has(other), false);
    assert.ok(await sources.toolTurn('live','now'));
    await writeFile(path, '{}\n');
    assert.equal(await sources.toolTurn('live','now'), undefined);
    assert.equal(sources['toolReaders'].size, 0);
});

test('an inaccessible known other source cannot block live reads or authorize its own session', async t => {
    const { sources, other, rollout, root } = await fixture(t);
    t.mock.timers.enable({apis:['Date'], now:Date.now()});
    await writeFile(other, rollout('other'));
    assert.ok(await sources.toolTurn('live','now'));
    assert.ok(await sources.toolTurn('other','now'));
    const open = fs.open;
    let denied = true;
    const mock = t.mock.method(fs, 'open', (path: string, flags: number) => {
        if (denied && path === other) throw Object.assign(new Error('read denied'), {code:'EACCES'});
        return open(path, flags);
    });
    syncBuiltinESMExports();
    t.after(() => {mock.mock.restore(); syncBuiltinESMExports();});
    await assert.rejects(sources.toolTurn('other','now'), {code:'EACCES'});
    assert.equal(sources['toolReaders'].has(other), false, 'a failed body read must drop the old snapshot');
    await appendFile(other, '{}\n');
    t.mock.timers.tick(11000);
    for (let i = 0; i < 3; i++) assert.ok(await sources.toolTurn('live','now'));
    assert.equal(sources['toolReaders'].has(other), false);
    await assert.rejects(sources.toolTurn('other','now'), {code:'EACCES'});
    denied = false;
    assert.ok(await sources.toolTurn('other','now'));
    // The old file's ID cannot exclude a replacement, even at the same path.
    const replacement = join(root, 'next');
    await writeFile(replacement, rollout('live'));
    await rename(replacement, other);
    denied = true;
    t.mock.timers.tick(11000);
    await assert.rejects(sources.toolTurn('live','now'), {code:'EACCES'});
    await assert.rejects(sources.toolTurn('live','now'), {code:'EACCES'});
});
