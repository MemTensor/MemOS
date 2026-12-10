import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile, appendFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { CodexCapture } from '../../src/server/codex-capture.ts';
import { Store } from '../helpers/configured-service.ts';

test('only the live tail of a verified linear paginated Codex rollout owns tools', async t => {
    const root = await mkdtemp(join(tmpdir(), 'codex-paginated-'));
    const store = new Store(':memory:');
    const c = new CodexCapture(store, { codexRoots: [root] });
    t.after(async () => { store.close(); await rm(root, {recursive: true, force: true}); });
    const row = (ordinal: number, type: string, payload: unknown) => JSON.stringify({ordinal, type, payload, timestamp: '2026-12-10T12:00:00.000Z'}) + '\n';
    const meta = {id: 'thread', session_id:'thread', cwd:root, source:'vscode', thread_source:'user', history_mode:'paginated', context_window:{window_id:'w'}};
    const event = (ordinal: number, type: string, turn_id: string) => row(ordinal, 'event_msg', {type, turn_id});
    const first = join(root,'rollout-1.jsonl'), second = join(root,'rollout-2.jsonl'), branch = join(root,'rollout-branch.jsonl');
    const prefix = row(0, 'session_meta', meta) + event(1, 'task_started', 'ended') + event(2, 'task_complete', 'ended');
    const base = {thread_id:'thread', end_ordinal_exclusive:3, end_byte_offset:Buffer.byteLength(prefix)};
    const header = (changes: object = {}) => row(3, 'session_meta', {...meta, history_base:base, ...changes});
    await writeFile(first, prefix + event(3, 'task_started', 'discarded') + event(4, 'turn_aborted', 'discarded'));
    await writeFile(second, header() + event(4, 'task_started', 'now'));
    const lookup = (turn: string) => c.toolTurn('thread', turn);
    assert.ok(await lookup('now'));
    assert.equal(await lookup('discarded'), undefined);
    await writeFile(branch, header() + event(4, 'task_started', 'fork'));
    assert.equal(await lookup('now'), undefined);
    await rm(branch);
    for (const changes of [{history_base:{...base,end_byte_offset:base.end_byte_offset-1}}, {history_base:{...base,end_ordinal_exclusive:4}}, {history_base:{...base,thread_id:'other'}}, {context_window:{window_id:'other'}}]) {
        await writeFile(second, header(changes) + event(4, 'task_started', 'now'));
        assert.equal(await lookup('now'), undefined);
    }
    await writeFile(second, header() + event(4, 'task_started', 'now'));
    await writeFile(first, prefix.replace('"ordinal":1', '"ordinal":7'));
    assert.equal(await lookup('now'), undefined, 'matching byte counts cannot repair noncontiguous history');
    await writeFile(first, prefix + event(3, 'task_started', 'discarded') + event(4, 'turn_aborted', 'discarded'));
    await appendFile(first, event(5, 'task_started', 'competing-live'));
    assert.equal(await lookup('now'), undefined);
    assert.equal(await lookup('competing-live'), undefined);
});
