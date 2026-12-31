import test from 'node:test';
import assert from 'node:assert/strict';
import { appendFile, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { parseCodexRollout, readCodexRollout } from '../../src/adapters/codex-cli/rollout.ts';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';

const cwd = '/work', current_date = '2026-12-30', timezone = 'UTC';
const filesystem = '<filesystem><workspace_roots><root>/work</root></workspace_roots></filesystem>';
const environment = `<environment_context>
  <cwd>/work</cwd>
  <shell>zsh</shell>
  <current_date>2026-12-30</current_date>
  <timezone>UTC</timezone>
  ${filesystem}
</environment_context>`;
const local = { cwd, shell: 'zsh', status: 'ready' };
const world = { full: true, state: { environments: { environments: { local }, current_date, timezone, filesystem } } };
const meta = { id: 'session', cli_version: '0.149.0', source: 'exec', cwd };
const turn = { turn_id: 't', cwd, current_date, timezone };
const clock = (n: number) => new Date(Date.UTC(2026, 11, 30, 1, 2, n)).toISOString();
const input = (text: string) => ({ type: 'input_text', text });
const message = (id: string, text: string, time: number) => ({
    type: 'message', role: 'user', id, content: [input(text)],
    internal_chat_message_metadata_passthrough: { turn_id: 't', create_time: clock(time) },
});
const candidate = message('env', environment, 3);
const row = (type: string, payload: object, ordinal: number) => JSON.stringify({ type, payload, timestamp: clock(ordinal + 10), ordinal }) + '\n';
const start = row('session_meta', meta, 0) + row('event_msg', { type: 'task_started', turn_id: 't' }, 1);
const developer = row('response_item', { type: 'message', role: 'developer', content: [input('instructions')] }, 2);
const init = row('response_item', candidate, 3);
const context = row('world_state', world, 4) + row('turn_context', turn, 5);
const answer = row('response_item', { type: 'message', id: 'a', role: 'assistant', content: 'done' }, 8)
    + row('event_msg', { type: 'task_complete', turn_id: 't' }, 9);
function prompt(text: string) {
    return row('response_item', message('u', text, 6), 6)
        + row('event_msg', { type: 'item_completed', turn_id: 't', item: { type: 'UserMessage', id: 'mirror', content: [{ type: 'text', text }] } }, 7);
}
const prefix = start + developer;
const records = (lines: string) => parseCodexRollout(lines).turns.flatMap(t => t.records);

const spaced = ' \r\n' + environment.replace(/>\s*</g, '>\r\n\t<').replace('>zsh<', '> zsh <') + '\n';

test('Codex exec identifies the native environment independently of release and XML formatting', () => {
    for (const [header, block] of [
        [prefix.replace('0.149.0', '0.171.0'), environment],
        [prefix, spaced],
        [prefix, environment.replace(/>\s+</g, '><')],
        [prefix, environment.replace('  <cwd>/work</cwd>\n  <shell>zsh</shell>', '  <shell>zsh</shell>\n  <cwd>/work</cwd>')],
    ]) {
        const raw = header + row('response_item', message('env', block, 3), 3) + context + prompt(block) + answer;
        const result = records(raw);
        assert.deepEqual(result.map(r => r.message.id), ['u', 'a']);
        assert.deepEqual(result[0]!.message.content, [input(block)]);
    }
});

test('Codex exec removes only the initial world-state copy, keeping prompt clocks and upload', () => {
    for (const text of ['question', environment]) {
        const raw = prefix + init + context + prompt(text) + answer;
        const snapshot = parseCodexRollout(raw);
        assert.deepEqual(snapshot.gaps, []);
        assert.deepEqual(snapshot.turns[0]!.gaps, []);
        const rows = snapshot.turns[0]!.records;
        assert.deepEqual(rows.map(r => r.message.id), ['u', 'a']);
        assert.deepEqual(rows.map(r => r.sourceOrdinal), [6, 8]);
        assert.deepEqual(rows[0]!.message.content, [input(text)]);
        assert.deepEqual(filterUploadTraces(rows, 'codex-cli').map(r => [r.message.role, r.message.chat_time]),
            [['user', clock(6)], ['assistant', clock(18)]]);
    }
});

test('Codex preserves explicit user provenance, quotes, mixed input and unverified environment text', () => {
    const marked = (fields: object) => ({ ...candidate, internal_chat_message_metadata_passthrough: {
        ...candidate.internal_chat_message_metadata_passthrough, ...fields,
    } });
    for (const value of [
        marked({ content_item_kinds: ['user.text'] }),
        marked({ provenance: { type: 'user' } }),
        { ...candidate, provenance: { type: 'user' } },
        { ...candidate, content: [{ ...input(environment), provenance: { type: 'user' } }] },
        marked({ content_item_metadata: [{ provenance: { type: 'user' } }] }),
        { ...candidate, content: [input(environment), input('question')] },
        { ...candidate, content: [input('quote\n' + environment)] },
        { ...candidate, content: [input(environment + '\nquestion')] },
        { ...candidate, content: [input(environment.replace('zsh', 'fish'))] },
        { ...candidate, content: [input(environment.replace('/work', '/other'))] },
        { ...candidate, content: [input(environment.replace(filesystem, '<filesystem/>'))] },
        { ...candidate, content: [input(environment.replace('UTC', 'Europe/Paris'))] },
        { ...candidate, content: [input(environment.replace('2026-12-30', '2026-12-31'))] },
        { ...candidate, content: [input(environment.replace('<root>/work', '<root>/other'))] },
        { ...candidate, content: [input(environment.replace('<shell>', '<cwd>/work</cwd><shell>'))] },
        { ...candidate, content: [input(environment.replace('<shell>', 'comment<shell>'))] },
        { ...candidate, content: [input('~~~xml\n' + spaced + '\n~~~')] },
    ]) {
        assert.deepEqual(records(prefix + row('response_item', value, 3) + context + prompt('question') + answer)[0]!.message.content, value.content);
    }
    for (const lines of [
        start + init + context,
        prefix + init + row('turn_context', turn, 5),
        prefix + init + row('world_state', { ...world, full: false }, 4) + row('turn_context', turn, 5),
        prefix + init + row('world_state', world, 4) + row('turn_context', { ...turn, turn_id: 'other' }, 5),
        prefix + init + row('world_state', world, 4) + row('turn_context', { ...turn, cwd: '/other' }, 5),
        prefix.replace('"exec"', '"cli"') + init + context,
        prefix + init + row('world_state', { ...world, turn_id: 'other' }, 4) + row('turn_context', turn, 5),
        prefix + init + row('world_state', world, 4) + row('turn_context', { ...turn, timezone: 'other' }, 5),
        prefix + context + init,
    ]) {
        assert.deepEqual(records(lines + prompt('question') + answer)[0]!.message.content, candidate.content);
    }
});

test('Codex world-state confirmation survives split reads and serialized reader checkpoints', async t => {
    const dir = await mkdtemp(join(tmpdir(), 'codex-env-'));
    t.after(() => rm(dir, { recursive: true, force: true }));
    const file = join(dir, 'rollout.jsonl');
    await writeFile(file, '');
    const info = row('event_msg', { type: 'token_count' }, 2);
    const withMetadata = { ...candidate, content: [input(spaced)], channel: 'final', internal_chat_message_metadata_passthrough: {
        ...candidate.internal_chat_message_metadata_passthrough, extra: 'metadata',
    } };
    const body = prefix.replace('0.149.0', '0.171.0') + info + row('response_item', withMetadata, 3) + info + context + prompt('question') + answer;
    let result = await readCodexRollout(file);
    for (const line of body.trimEnd().split('\n')) {
        await appendFile(file, line + '\n');
        result = await readCodexRollout(file, JSON.parse(JSON.stringify(result.state)));
        assert.ok(!result.snapshot.turns.some(turn => turn.records.some(r => r.message.id === 'env')));
        assert.ok(!result.state.parser.snapshot.turns.some(turn => turn.records.some(r => r.message.id === 'env')));
    }
    assert.deepEqual(result.snapshot.turns[0]!.records.map(r => r.message.id), ['u', 'a']);
    assert.deepEqual(JSON.parse(JSON.stringify(result.snapshot)), JSON.parse(JSON.stringify(parseCodexRollout(body, file))));
});

test('Codex restores a pending candidate before processing contradictory or invalid evidence', () => {
    for (const evidence of [row('event_msg', { type: 'task_complete', turn_id: 't' }, 4), 'invalid json\n', row('world_state', world, 4) + 'invalid json\n']) {
        const rows = records(prefix + init + evidence + prompt('question') + answer);
        assert.deepEqual(rows.map(r => [r.message.id, r.message.chat_time]), [['env', clock(3)], ['u', clock(6)], ['a', clock(18)]]);
    }
});
