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

const instructions = '# AGENTS.md instructions for /work\n\n<INSTRUCTIONS>\nprivate rules\n</INSTRUCTIONS>';
const env = '<environment_context>\n<new_field>private path</new_field>\n</environment_context>';
test('unmarked host blocks are removed before capture and upload, independently of source, version and turn position', () => {
    for (const source of ['cli', 'exec', 'vscode', 'app-server']) {
        const header = row('session_meta', { id:'session', source, cwd }, 0);
        const task = row('event_msg', { type:'task_started', turn_id:'t' }, 1);
        const injected = { ...candidate, content: [input(instructions), input(env)] };
        const mixed = { ...message('u', 'unused', 6), content: [input(env), input('question'), input(instructions)] };
        const rows = records(header + task + row('response_item', injected, 2) + context +
            row('response_item', mixed, 6) + row('response_item', injected, 7) + answer);
        assert.deepEqual(rows.map(r=>r.message.id), ['u','a']);
        assert.deepEqual(rows[0].message.content, [input('question')]);
        assert.doesNotMatch(JSON.stringify(rows), /private rules|private path/);
        assert.deepEqual(filterUploadTraces(rows, 'codex-cli').map(r=>[r.message.content,r.message.chat_time]),
            [['question',clock(6)],['done',clock(18)]]);
    }
});

test('legacy upload filters only host-supplied user blocks and leaves evidence unchanged', () => {
    const rows = [
        {role:'user',content:instructions+'\n'+env},
        {role:'user',content:[input(env),input('Why does AGENTS.md matter?')]},
        {role:'tool',tool_call_id:'tool',content:instructions},
        {role:'assistant',content:env},
    ].map(message=>({raw:{},message}));
    const original = structuredClone(rows);
    const result = filterUploadTraces(rows,'codex-cli');
    assert.deepEqual(result.map(r=>r.message.content), ['Why does AGENTS.md matter?',instructions,env]);
    assert.deepEqual(rows, original);
});

test('explicit user examples and mixed provenance survive capture and replay', () => {
    const value = { ...candidate, content:[input(instructions),input(env),input('question')], internal_chat_message_metadata_passthrough:{
        turn_id:'t', content_item_kinds:['agents_md.instructions','user.text','user.text'],
    }};
    const rows = records(prefix + row('response_item',value,3) + context + answer);
    assert.deepEqual(rows[0].message.content,[input(env),input('question')]);
    assert.equal(filterUploadTraces(rows,'codex-cli')[0].message.content,env+'\nquestion');
});

test('unmarked consecutive envelopes, truncated context and user text with similar prefixes', () => {
    const host = instructions.replace(' for /work','').replace('private rules','İ').replaceAll('\n','\r\n');
    const combined = host + '\n<environment-context version="2">private</environment-context>\nquestion';
    const values = [combined, '<environment_context>truncated', '<permissions-example>example</permissions-example>'];
    const rows = values.map(content => ({raw:{}, message:{role:'user', content}}));
    assert.deepEqual(filterUploadTraces(rows, 'codex-cli').map(r => r.message.content), ['question', values[2]]);
});

test('structured host markers are filtered across adapters without matching user prose', () => {
    for (const agent of ['codex-cli','claude-code','qwen-code','qwenwork-cn']) {
        const rows = [
            {raw:{source:{kind:'system_prompt'}},message:{role:'user',content:'hidden'}},
            {raw:{},message:{role:'user',content:[{type:'environment_context',text:'hidden'},input('explain system_prompt')]}},
        ];
        assert.deepEqual(filterUploadTraces(rows, agent).map(r=>r.message.content), ['explain system_prompt'], agent);
    }
});

test('unknown Codex labels fall back to content and literal tags stay readable', () => {
    for (const fields of [
        {provenance:{type:'human'}},
        {provenance:{type:'new-origin'}},
        {internal_chat_message_metadata_passthrough:{content_item_kinds:['input_text']}},
    ]) {
        const project = (text:string) => filterUploadTraces([{raw:{payload:fields},message:{role:'user',content:text}}], 'codex-cli');
        for (const text of ['normal question', '<permissions> 功能如何使用？', '<environment_context> 是什么？', 'example:\n```xml\n'+env+'\n```']) {
            assert.equal(project(text)[0]?.message.content,text);
        }
        assert.deepEqual(project(instructions+'\n'+env), []);
        assert.equal(project('question\n'+env)[0]?.message.content,'question');
    }
});

test('a typed mirror confirms a literal example, but unmarked host-only input never reaches upload', () => {
    const raw = prefix + init + context + prompt(environment) + answer;
    const rows = records(raw);
    assert.deepEqual(filterUploadTraces(rows,'codex-cli').map(r=>r.message.content),[environment,'done']);
    const cli = records(prefix.replace('"exec"', '"cli"') + init + context + prompt('question') + answer);
    assert.deepEqual(filterUploadTraces(cli,'codex-cli').map(r=>r.message.content),['question','done']);
});

test('mirror identity cannot promote a mixed host message or discard a literal XML example', () => {
    for (const id of ['u','mirror']) {
        const project = (text:string) => {
            const body = prompt(text).replace('"id":"mirror"', '"id":"'+id+'"');
            return filterUploadTraces(records(prefix + context + body + answer), 'codex-cli').map(r=>r.message.content);
        };
        assert.deepEqual(project(environment), [environment,'done']);
        assert.deepEqual(project('question\n'+env), ['question','done']);
        assert.deepEqual(project(env+'\n'+instructions), ['done']);
    }
});
