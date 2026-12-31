import { test } from 'node:test';
import assert from 'node:assert/strict';
import { appendFile, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { parseCodexRollout, readCodexRollout } from '../../src/adapters/codex-cli/rollout.ts';

const epoch = Date.parse('2026-01-01T00:00:00.000Z');
const iso = (ms: number) => new Date(epoch + ms).toISOString();
const event = (payload: object) => ({ type: 'event_msg', payload, timestamp: iso(30) });
const item = (value: object) => event({ type: 'item_completed', item: value, started_at_ms: epoch + 10, completed_at_ms: epoch + 20 });
const response = (payload: object, ms = 5) => ({ type: 'response_item', payload, timestamp: iso(ms) });
const start = (turn_id: string) => event({ type: 'task_started', turn_id });
const head = [{ type: 'session_meta', payload: { id: 's', cwd: '/work', source: 'cli' } }, start('t')];
const jsonl = (rows: object[]) => rows.map(row => JSON.stringify(row)).join('\n') + '\n';
function parse(...rows: object[]) {
    const snapshot = parseCodexRollout(jsonl([...head, ...rows]));
    assert.deepEqual(snapshot.gaps, []);
    const turn = snapshot.turns[0]!;
    assert.deepEqual(turn.gaps, []);
    return turn;
}
const calls = (turn: ReturnType<typeof parse>) => turn.records.flatMap(r => r.message.tool_calls ?? []) as {id?: string; function: {name: string; arguments: string}}[];
const outputs = (turn: ReturnType<typeof parse>) => turn.records.filter(r => r.message.role === 'tool').map(r => r.message);

test('standalone search retains each action and its own results and clocks, including an empty result list', () => {
    for (const type of ['search', 'openPage', 'findInPage', 'other']) {
        const action = { type, queries: ['x'], url: 'https://example.org' };
        const search = { type: 'Extension', kind: 'web.search', id: 's', query: 'x', action };
        const turn = parse(item({ ...search, results: [] }), item({ ...search, results: [] }));
        assert.deepEqual(calls(turn).map(call => call.function.name), ['web_search']);
        assert.deepEqual(JSON.parse(calls(turn)[0]!.function.arguments), { query: 'x', action });
        assert.deepEqual(outputs(turn).map(o => [o.tool_call_id, o.content]), [['s', '[]']]);
        assert.deepEqual(turn.records.map(r => r.message.chat_time), [iso(10), iso(20)]);
        assert.equal(outputs(parse(item(search))).length, 0);
        assert.equal(outputs(parse(item({ ...search, results: null }))).length, 0);
    }
});

test('hosted web search and old web_search_end share one invocation, including when its response arrives last', () => {
    const action = { type: 'search', query: 'x' }, results = [{ title: 'found' }];
    const raw = response({ type: 'web_search_call', id: 's', status: 'completed', action });
    const done = item({ type: 'WebSearch', id: 's', query: 'x', action, results });
    const legacy = event({ type: 'web_search_end', call_id: 's', query: 'x', action, results });
    for (const rows of [[raw, done, legacy], [legacy, done, raw], [legacy]]) {
        const turn = parse(...rows);
        assert.equal(calls(turn).length, 1);
        assert.deepEqual(outputs(turn).map(o => JSON.parse(String(o.content))), [results]);
        assert.deepEqual(JSON.parse(calls(turn)[0]!.function.arguments).action, action);
    }
});

test('sleep and collaboration mirrors preserve response arguments, result and timestamps in either order', () => {
    for (const [namespace, name, done] of [
        ['clock', 'sleep', { type: 'Extension', kind: 'clock.sleep', durationMs: 70 }],
        ['collaboration', 'wait_agent', { type: 'CollabAgentToolCall', tool: 'wait', status: 'completed', agents_states: {}, receiver_thread_ids: [] }],
    ] as const) {
        const raw = response({ type: 'function_call', name, namespace, call_id: 'one', arguments: '{"native":true}' });
        const out = response({ type: 'function_call_output', call_id: 'one', output: 'native result' }, 25);
        const mirror = item({ ...done, id: 'one' });
        for (const rows of [[raw, mirror, out], [mirror, raw, out], [raw, out, mirror]]) {
            const turn = parse(...rows);
            assert.deepEqual(calls(turn).map(call => call.function), [{ name: namespace + '.' + name, arguments: '{"native":true}' }]);
            assert.deepEqual(outputs(turn).map(o => o.content), ['native result']);
            assert.deepEqual(turn.records.map(r => r.message.chat_time), [iso(5), iso(25)]);
            if (name === 'wait_agent') assert.equal(outputs(turn)[0]!.status, 'completed');
            assert.deepEqual(turn.expectedChildren, []);
        }
        assert.equal(calls(parse(mirror))[0]!.function.name, namespace + '.' + name);
    }
});

test('standalone collaboration distinguishes child dispatch, failure and non-dispatch operations', () => {
    const action = (tool: string, status = 'completed') => item({ type: 'CollabAgentToolCall', id: tool, tool, status, receiver_thread_ids: ['child'], agents_states: {} });
    const turn = parse(action('spawn_agent'), action('send_input'), action('close_agent'), action('resume_agent'));
    assert.deepEqual(calls(turn).map(call => call.function.name), ['collaboration.spawn_agent', 'collaboration.send_input', 'collaboration.close_agent', 'collaboration.resume_agent']);
    assert.deepEqual(turn.expectedChildren.map(c => [c.agentId, c.status]), [['child', 'started']]);
    assert.equal(parse(action('spawn_agent', 'failed')).expectedChildren[0]?.status, 'failed');
});

test('MCP error-only and dynamic tool completions retain results and statuses, legacy Result unwraps once', () => {
    const invocation = { server: 'host', tool: 'lookup', arguments: { key: 'a' } };
    const turn = parse(item({ type: 'McpToolCall', id: 'm', ...invocation, status: 'failed', error: { message: 'denied' } }),
        event({ type: 'mcp_tool_call_end', call_id: 'legacy', invocation, result: { Err: 'offline' } }),
        event({ type: 'mcp_tool_call_end', call_id: 'ok', invocation, result: { Ok: { content: [] } } }),
        item({ type: 'DynamicToolCall', id: 'd', namespace: 'ns', tool: 'run', arguments: {}, status: 'completed', content_items: [{ type: 'inputText', text: 'result' }], success: true }),
        item({ type: 'DynamicToolCall', id: 'e', tool: 'run', arguments: {}, status: 'failed', success: false, error: 'failure' }));
    assert.deepEqual(calls(turn).map(c => c.function.name), ['mcp__host__lookup', 'mcp__host__lookup', 'mcp__host__lookup', 'ns.run', 'run']);
    assert.deepEqual(outputs(turn).map(o => o.status), ['failed', 'failed', 'completed', 'completed', 'failed']);
    for (const [i, value] of ['denied', 'offline', 'content', 'result', 'failure'].entries()) assert.ok(String(outputs(turn)[i]!.content).includes(value));
});

test('tool discovery summarizes definitions and never pairs records by position or invents a call ID', () => {
    const lookup = { type: 'tool_search_call', execution: 'client', arguments: { query: 'x' } };
    const result = { type: 'tool_search_output', execution: 'client', status: 'completed', tools: [{type: 'function', name: 'listed_only', parameters: { secretSchema: true }}] };
    const turn = parse(response({ ...lookup, call_id: 'lookup' }), response({ ...result, call_id: 'lookup' }), response(lookup), response(result));
    assert.deepEqual(calls(turn).map(c => [c.function.name, c.id]), [['tool_search', 'lookup'], ['tool_search', undefined]]);
    assert.deepEqual(outputs(turn).map(o => o.tool_call_id), ['lookup', undefined]);
    assert.match(String(outputs(turn)[0]!.content), /listed_only/);
    assert.doesNotMatch(JSON.stringify(turn), /secretSchema/);
});

test('image calls store the status and saved artifact, omitting every copy of image bytes', () => {
    const image = { id: 'image', status: 'completed', result: 'IMAGE_BYTES' };
    const raw = response({ ...image, type: 'image_generation_call' });
    for (const done of [item({ ...image, type: 'ImageGeneration', saved_path: '/tmp/art.png' }),
        item({ ...image, type: 'Extension', kind: 'image_gen.generation', savedPath: '/tmp/art.png' }),
        event({ type: 'image_generation_end', call_id: image.id, status: image.status, result: image.result, saved_path: '/tmp/art.png' })]) {
        for (const rows of [[raw, done], [done, raw], [done]]) {
            const turn = parse(...rows);
            assert.equal(calls(turn).length, 1);
            assert.equal(outputs(turn).length, 1);
            assert.match(String(outputs(turn)[0]!.content), /art\.png/);
            assert.doesNotMatch(JSON.stringify(turn), /IMAGE_BYTES/);
        }
    }
});

test('legacy patch and subagent events preserve source IDs, activity time and error output', () => {
    const turn = parse(event({ type: 'patch_apply_end', call_id: 'patch', status: 'failed', changes: {}, stderr: 'failure' }),
        event({ type: 'sub_agent_activity', event_id: 'act', kind: 'started', agent_thread_id: 'worker', agent_path: '/root/w', occurred_at_ms: epoch + 7 }));
    assert.deepEqual(calls(turn).map(c => c.id), ['patch']);
    assert.match(String(outputs(turn)[0]!.content), /failure/);
    assert.equal(turn.expectedChildren[0]?.agentId, 'worker');
    assert.equal(turn.records.at(-1)?.message.chat_time, iso(7));
});

test('control records are not user prompts or final answers; rollback counts user turns, not raw task boundaries', () => {
    const startAlias = event({ type: 'turn_started', turn_id: 'one' });
    const finishAlias = event({ type: 'turn_complete', turn_id: 'one' });
    const user = response({ type: 'message', role: 'user', content: 'keep' });
    const rows = [head[0]!, startAlias, user, ...['Plan', 'HookPrompt', 'EnteredReviewMode', 'ExitedReviewMode'].map(type => item({ type, id: type, text: 'control' })),
        ...['thread_goal_updated', 'context_compacted', 'entered_review_mode', 'exited_review_mode'].map(type => event({type})),
        response({type: 'context_compaction'}), finishAlias, start('two'), user, start('three'), event({ type: 'thread_rolled_back', num_turns: 1 })];
    const snapshot = parseCodexRollout(jsonl(rows));
    assert.deepEqual(snapshot.gaps, []);
    assert.deepEqual(snapshot.turns.map(t => [t.nativeTurnId, t.status, t.gaps, t.records.length]), [['one', 'completed', [], 1]]);
});

test('invalid identities and unknown extensions or actions still mark the turn incomplete', () => {
    const snapshot = parseCodexRollout(jsonl([...head, item({ type: 'Extension', kind: 'web.search' }),
        item({ type: 'Extension', kind: 'future.kind', id: 'x' }), item({ type: 'CollabAgentToolCall', id: 'y', tool: 'future_action' }),
        event({ type: 'future_event' }), response({ type: 'future_response' })]));
    assert.deepEqual(snapshot.turns[0]!.gaps.map(g => g.split(':')[0]), ['tool_identity_missing', 'unknown_response', 'unknown_response', 'unknown_event', 'unknown_response']);
});

test('append, checkpoint resume and full replay agree without mutating the prior snapshot or merging across turns', async t => {
    const dir = await mkdtemp(join(tmpdir(), 'codex-protocol-'));
    t.after(() => rm(dir, { recursive: true, force: true }));
    const path = join(dir, 'rollout.jsonl');
    const wait = item({ type: 'CollabAgentToolCall', tool: 'wait', id: 'x', status: 'completed', agents_states: {} });
    const before = jsonl([...head, wait]), after = jsonl([response({ type: 'function_call', call_id: 'x', name: 'wait_agent', arguments: '{}' }),
        response({ type: 'function_call_output', call_id: 'x', output: 'done' }), start('next'), wait]);
    await writeFile(path, before);
    const first = await readCodexRollout(path);
    const saved = JSON.stringify(first);
    await appendFile(path, after);
    const next = await readCodexRollout(path, JSON.parse(JSON.stringify(first.state)));
    assert.equal(JSON.stringify(first), saved);
    assert.deepEqual(JSON.parse(JSON.stringify(next.snapshot)), JSON.parse(JSON.stringify(parseCodexRollout(before + after, path))));
    assert.deepEqual(next.snapshot.turns.map(t => [t.gaps, calls(t).length, outputs(t).length]), [[[], 1, 1], [[], 1, 1]]);
});

test('extension kinds cannot masquerade as TurnItems or raw responses, and unknown wire types stay visible', () => {
    const snapshot = parseCodexRollout(jsonl([...head,
        item({ type: 'Extension', kind: 'CommandExecution', id: 'one' }),
        response({ type: 'Extension', kind: 'web.search', id: 'two' }),
        item({ type: 'web.search', id: 'three' }),
        item({ type: 'tool_search_output', call_id: 'four', tools: [] }),
    ]));
    assert.equal(snapshot.turns[0]!.gaps.length, 4);
    assert.equal(snapshot.turns[0]!.records.length, 0);
});

test('the checked-in reader version cannot retain unsupported-event gaps from an older checkpoint', async t => {
    const dir = await mkdtemp(join(tmpdir(), 'codex-reparse-'));
    t.after(() => rm(dir, { recursive: true, force: true }));
    const path = join(dir, 'rollout.jsonl');
    await writeFile(path, jsonl([...head, item({ type: 'Extension', kind: 'web.search', id: 'known', query: 'x' })]));
    const old = await readCodexRollout(path);
    old.state.parser.snapshot.turns[0]!.gaps.push('unknown_response:Extension:3');
    const reread = await readCodexRollout(path, JSON.parse(JSON.stringify({ ...old.state, version: 12 })));
    assert.equal(reread.changed, true);
    assert.deepEqual(reread.snapshot.turns[0]!.gaps, []);
    assert.equal(calls(reread.snapshot.turns[0]!).length, 1);
});

test('a sleep display item does not invent a wake-up result, and unbound generation items never persist bytes', async t => {
    const sleep = parse(item({type: 'Extension', kind: 'clock.sleep', id: 'sleep', durationMs: 500}));
    assert.equal(outputs(sleep).length, 0);
    const dir = await mkdtemp(join(tmpdir(), 'codex-media-'));
    t.after(() => rm(dir, { recursive: true, force: true }));
    const path = join(dir, 'rollout.jsonl');
    await writeFile(path, jsonl([head[0]!, item({ type: 'Extension', kind: 'image_gen.generation', id: 'img',
        status: 'completed', savedPath: '/tmp/img.png', image: { type: 'inline', result: 'IMAGE_BYTES' }, result: 'IMAGE_BYTES' })]));
    const pending = await readCodexRollout(path);
    assert.doesNotMatch(JSON.stringify(pending.state), /IMAGE_BYTES/);
    await appendFile(path, jsonl([start('t')]));
    const next = await readCodexRollout(path, pending.state);
    assert.match(String(outputs(next.snapshot.turns[0]!)[0]?.content), /img\.png/);
});

test('rollback with zero, missing or excessive turns accounts only for recorded instruction boundaries', () => {
    const user = response({ type: 'message', role: 'user', content: 'x' });
    const roll = (num_turns: unknown) => event({ type: 'thread_rolled_back', num_turns });
    const kept = parse(user, roll(0));
    assert.equal(kept.records.length, 1);
    const malformed = parseCodexRollout(jsonl([...head, user, roll(-1)]));
    assert.match(malformed.turns[0]!.gaps[0]!, /invalid_rollback/);
    const undone = parseCodexRollout(jsonl([...head, user, roll(10), start('again'), user]));
    assert.deepEqual(undone.turns.map(t => t.nativeTurnId), ['again']);
});

test('hosted file search and code interpreter retain structured inputs, outputs and host times', () => {
    const queries = ['中文', 'other'], results = [{ file_id: 'file', filename: 'a.txt', score: 0.9, text: 'hit' }];
    const code = 'print("hello")', outputsList = [{ type: 'logs', logs: 'hello' }];
    const turn = parse(response({ type: 'file_search_call', id: 's', queries, results, status: 'completed' }),
        response({ type: 'code_interpreter_call', id: 'i', code, container_id: 'c', outputs: outputsList, status: 'completed' }, 7));
    assert.deepEqual(calls(turn).map(c => [c.id, c.function.name, JSON.parse(c.function.arguments)]), [
        ['s', 'file_search', { queries }], ['i', 'code_interpreter', { code, container_id: 'c' }],
    ]);
    assert.deepEqual(outputs(turn).map(o => [o.tool_call_id, JSON.parse(String(o.content)), o.status]),
        [['s', results, 'completed'], ['i', outputsList, 'completed']]);
    assert.deepEqual(turn.records.map(r => r.message.chat_time), [iso(5), iso(5), iso(7), iso(7)]);
    for (const result of [[], null, undefined]) {
        const optional = parse(response({ type: 'file_search_call', id: 's', queries, results: result }),
            response({ type: 'code_interpreter_call', id: 'i', code: null, container_id: 'c', outputs: result }));
        assert.equal(calls(optional).length, 2);
        assert.deepEqual(outputs(optional).map(o => o.content), result ? ['[]', '[]'] : []);
    }
});

test('MCP successful results, tool errors and invocation errors retain their documented bodies', () => {
    const call = { type: 'McpToolCall', server: 'host', tool: 'read', arguments: {} };
    const content = [{ type: 'text', text: 'body' }];
    const turn = parse(item({ ...call, id: 'ok', status: 'completed', result: { content } }),
        item({ ...call, id: 'tool', status: 'failed', result: { content, isError: true } }),
        item({ ...call, id: 'invoke', status: 'failed', error: { message: 'offline' } }));
    assert.deepEqual(outputs(turn).map(m => [m.status, JSON.parse(String(m.content))]), [
        ['completed', { content }], ['failed', { content, isError: true }], ['failed', { message: 'offline' }],
    ]);
});

test('only a matching pair of native tool records covers an unmapped extension or collaboration display item', () => {
    const call = response({ type: 'function_call', call_id: 'x', name: 'delegate', arguments: '{}' });
    const out = response({ type: 'function_call_output', call_id: 'x', output: 'answer' }, 25);
    const custom = response({ type: 'custom_tool_call', call_id: 'x', name: 'edit', input: 'raw' });
    const result = response({ type: 'custom_tool_call_output', call_id: 'x', output: 'ok' }, 25);
    for (const display of [item({ type: 'Extension', kind: 'future.action', id: 'x' }),
        item({ type: 'CollabAgentToolCall', tool: 'future_action', id: 'x' })]) {
        for (const rows of [[call, out, display], [display, call, out], [call, display, out], [custom, display, result]]) {
            const turn = parse(...rows);
            assert.equal(calls(turn).length, 1);
            assert.deepEqual(outputs(turn).map(m => m.content), [rows[0] === custom ? 'ok' : 'answer']);
            assert.deepEqual(turn.records.map(r => r.message.chat_time), [iso(5), iso(25)]);
        }
        for (const rows of [[call], [out], [custom, out], [call, result], [call, start('other'), out],
            [response({ type: 'function_call', call_id: 'z', name: 'read', arguments: '{}' }), out]]) {
            const snapshot = parseCodexRollout(jsonl([...head, display, ...rows]));
            assert.match(snapshot.turns.find(t => t.nativeTurnId === 't')!.gaps[0]!, /^unknown_response:/);
        }
    }
    const invalid = parseCodexRollout(jsonl([...head, call, out, item({ type: 'Extension', id: 'x' }),
        item({ type: 'CollabAgentToolCall', id: 'x' }), item({ type: 'Other', id: 'x' }),
        response({ type: 'Extension', id: 'x', kind: 'future.action' })]));
    assert.equal(invalid.turns[0]!.gaps.length, 4);
});

test('a matching output arriving after a checkpoint resolves only its own missing display mapping', async t => {
    const dir = await mkdtemp(join(tmpdir(), 'codex-append-'));
    t.after(() => rm(dir, { recursive: true, force: true }));
    const path = join(dir, 'rollout.jsonl');
    const prefix = jsonl([...head, item({ type: 'Extension', kind: 'future.action', id: 'x' }),
        item({ type: 'Extension', kind: 'future.other', id: 'y' }),
        response({ type: 'function_call', call_id: 'x', name: 'read', arguments: '{}' })]);
    const suffix = jsonl([response({ type: 'function_call_output', call_id: 'x', output: 'answer' })]);
    await writeFile(path, prefix);
    const first = await readCodexRollout(path);
    const saved = JSON.stringify(first.state);
    await appendFile(path, suffix);
    const next = await readCodexRollout(path, JSON.parse(saved));
    assert.equal(first.snapshot.turns[0]!.gaps.length, 2);
    assert.deepEqual(next.snapshot.turns[0]!.gaps, first.snapshot.turns[0]!.gaps.slice(1));
    assert.deepEqual(JSON.parse(JSON.stringify(next.snapshot)), JSON.parse(JSON.stringify(parseCodexRollout(prefix + suffix, path))));
});

test('an MCP response with null output retains the invocation error, while empty successful output stays empty', () => {
    const call = { type: 'mcp_call', name: 'read', server_label: 'host', arguments: '{}' };
    const error = { type: 'mcp_protocol_error', code: -32603, message: 'read failed' };
    const turn = parse(response({ ...call, id: 'error', status: 'failed', output: null, error }),
        response({ ...call, id: 'empty', status: 'completed', output: '', error: null }),
        response({ ...call, id: 'pending', status: 'in_progress', output: null, error: null }));
    assert.deepEqual(outputs(turn).map(m => [m.tool_call_id, m.content]), [['error', JSON.stringify(error)], ['empty', '']]);
});

test('incomplete response fields cannot supply evidence for an unmapped display item', () => {
    const display = item({ type: 'Extension', id: 'x', kind: 'future.action' });
    const call = { type: 'function_call', call_id: 'x', name: 'read', arguments: '{}' };
    const output = { type: 'function_call_output', call_id: 'x', output: 'done' };
    for (const [input, result] of [
        [{ ...call, call_id: undefined, id: 'x' }, output], [call, { ...output, call_id: undefined, id: 'x' }],
        [{ ...call, name: undefined }, output], [call, { ...output, output: undefined }],
    ] as const) {
        const snapshot = parseCodexRollout(jsonl([...head, display, response(input), response(result)]));
        assert.equal(snapshot.turns[0]!.gaps.length, 1);
    }
});

test('only an explicit failed status produces a result when a hosted tool returns no body', () => {
    for (const tool of [
        { type: 'file_search_call', queries: ['term'], results: null },
        { type: 'web_search_call', action: { type: 'search', query: 'term' } },
        { type: 'code_interpreter_call', code: 'run()', container_id: 'c', outputs: null },
        { type: 'mcp_call', server_label: 'host', name: 'read', arguments: '{}', output: null, error: null },
    ]) {
        const run = (status: string) => parse(response({ ...tool, id: 'x', status }));
        for (const status of ['in_progress', 'incomplete', 'completed']) assert.equal(outputs(run(status)).length, 0);
        assert.deepEqual(outputs(run('failed')).map(m => [m.tool_call_id, m.status, m.content, m.chat_time]),
            [['x', 'failed', '', iso(5)]], tool.type);
    }
});

test('failure details and their source clock survive a status-only update in either order', () => {
    const search = { type: 'file_search_call', id: 'x', queries: ['term'], status: 'failed' };
    const empty = response(search, 6), details = response({ ...search, results: [{ text: 'partial' }] }, 8);
    for (const rows of [[empty, details], [details, empty]]) {
        const turn = parse(...rows);
        assert.equal(calls(turn).length, 1);
        assert.deepEqual(outputs(turn).map(m => [m.status, m.content, m.chat_time]),
            [['failed', '[{"text":"partial"}]', iso(8)]]);
    }
});

test('a new completed extension with a verifiable execution preserves clocks, falsey results and status', () => {
    for (const output of [false, 0, '', []]) {
        const done = item({ type: 'Extension', kind: 'new.lookup', id: 'op', arguments: { term: 'q' }, output, status: 'completed', extra: 'not retained' });
        const turn = parse(done, done);
        assert.deepEqual(calls(turn).map(c => [c.id, c.function.name, c.function.arguments]), [['op', 'new.lookup', '{"term":"q"}']]);
        assert.deepEqual(outputs(turn).map(m => [m.tool_call_id, m.content, m.status]), [['op', typeof output === 'string' ? output : JSON.stringify(output), 'completed']]);
        assert.deepEqual(turn.records.map(r => r.message.chat_time), [iso(10), iso(20)]);
        assert.doesNotMatch(JSON.stringify(turn), /not retained/);
    }
});

test('an ambiguous execution or unsupported envelope remains a blocking gap', () => {
    const valid = { type: 'Extension', kind: 'new.lookup', id: 'op', input: {}, result: 'ok' };
    for (const row of [
        item({ ...valid, id: ' ' }), item({ ...valid, call_id: 'other' }), item({ ...valid, args: { x: 1 } }),
        item({ ...valid, result: null }), item({ ...valid, status: 'running' }), item({ ...valid, success: false, status: 'completed' }),
        item({ ...valid, type: 'Unknown' }), response(valid), { ...item(valid), payload: { type: 'item_completed', item: valid, started_at_ms: epoch + 40, completed_at_ms: epoch } },
        { type: 'event_msg', payload: { type: 'item_completed', item: valid } },
    ]) {
        const turn = parseCodexRollout(jsonl([...head, row])).turns[0]!;
        assert.ok(turn.gaps.length, JSON.stringify(row));
        assert.deepEqual(turn.records, []);
    }
});

test('a compatible execution cannot mask inconsistent native evidence or an identity collision', () => {
    const extension = { type: 'Extension', kind: 'new.lookup', id: 'op', input: {}, result: 'ok' };
    const done = item(extension);
    const call = response({ type: 'function_call', call_id: 'op', name: 'new.lookup', arguments: '{}' });
    const out = response({ type: 'function_call_output', call_id: 'op', output: 'ok' }, 25);
    for (const rows of [[done, call, out], [call, out, done]]) {
        const turn = parse(...rows);
        assert.deepEqual(turn.records.map(r => r.message.chat_time), [iso(5), iso(25)]);
        assert.equal(calls(turn).length, 1);
        assert.equal(outputs(turn).length, 1);
    }
    for (const rows of [[done, call], [out, done], [done, item({ ...extension, result: 'different' })],
        [done, call, response({ ...out.payload, output: 'different' })], [call, out, item({ ...extension, call_id: 'other' })],
        [done, call, start('next'), out]]) {
        assert.ok(parseCodexRollout(jsonl([...head, ...rows])).turns[0]!.gaps.length);
    }
});

test('incremental evidence can suspend a fallback and later prove a mirror without changing an old snapshot', async t => {
    const dir = await mkdtemp(join(tmpdir(), 'codex-fallback-'));
    t.after(() => rm(dir, { recursive: true, force: true }));
    const path = join(dir, 'rollout.jsonl');
    const display = item({ type: 'Extension', kind: 'new.lookup', call_id: 'op', input: {}, result: 'ok' });
    const first = jsonl([...head, event({type:'token_count'}), display]);
    const call = jsonl([response({ type: 'function_call', call_id: 'op', name: 'new.lookup', arguments: '{}' })]);
    const result = jsonl([response({ type: 'function_call_output', call_id: 'op', output: 'ok' }, 25)]);
    await writeFile(path, first);
    const initial = await readCodexRollout(path);
    assert.equal(initial.snapshot.turns[0]!.displays?.[0]?.level, 'L1');
    const before = JSON.stringify(initial);
    await appendFile(path, call);
    const pending = await readCodexRollout(path, initial.state);
    assert.ok(pending.snapshot.turns[0]!.gaps.length);
    assert.equal(JSON.stringify(initial), before);
    await appendFile(path, result);
    const resumed = await readCodexRollout(path, JSON.parse(JSON.stringify(pending.state)));
    assert.equal(resumed.snapshot.turns[0]!.displays?.[0]?.level, 'L2');
    assert.deepEqual(resumed.snapshot.turns[0]!.gaps, []);
    assert.deepEqual(JSON.parse(JSON.stringify(resumed.snapshot)), JSON.parse(JSON.stringify(parseCodexRollout(first + call + result, path))));
});

test('standalone outputs and page snapshots never impersonate a native result or enter pending', () => {
    const end = event({ type: 'task_complete', turn_id: 't' });
    const standalone = ['browser_tabs', 'codex_apps_open_page', 'codex_apps_selected_page_part_2_of_3', 'run_tests'].flatMap(name => [
        response({ type: 'function_call_output', id: 'c', namespace: 'agent', name, output: 'PRIVATE' }),
        item({ type: 'FunctionCallOutput', id: 'c', name, output: 'PRIVATE' }),
    ]);
    const before = parseCodexRollout(jsonl([head[0]!, ...standalone]));
    assert.deepEqual(before.gaps, []);
    assert.deepEqual(before.turns, []);
    const call = response({ type: 'function_call', call_id: 'c', name: 'run_tests', arguments: '{}' });
    const result = response({ type: 'function_call_output', call_id: 'c', id: 'other', output: 'ok' });
    const missing = parseCodexRollout(jsonl([...head, call, ...standalone, end]));
    assert.deepEqual(missing.turns[0]!.gaps, ['unresolved_tool_pair:3']);
    const turn = parse(...standalone, call, result, ...standalone, end);
    assert.deepEqual(outputs(turn).map(m => m.content), ['ok']);
    assert.doesNotMatch(JSON.stringify(turn), /PRIVATE/);
});

test('a native call and result from different turns never complete one another', () => {
    const call = response({type:'function_call', name:'lookup', call_id:'c', arguments:'{}'});
    const output = response({type:'function_call_output', call_id:'c', output:'found'});
    const end = (turn_id:string) => event({type:'task_complete',turn_id});
    const split = parseCodexRollout(jsonl([...head, call, end('t'), start('other'), output, end('other')]));
    assert.ok(split.turns.every(turn => turn.gaps.length));
    assert.equal(parse(call, end('t'), output).records.length, 2);
    const conflict = event({ type:'item_completed', turn_id:'t', item:{type:'Extension', turn_id:'other', kind:'new.lookup', id:'c', args:{}, results:[]} });
    assert.match(parseCodexRollout(jsonl([...head, conflict])).turns[0]!.gaps[0]!, /turn_identity_conflict/);
});

test('a missing native result body or a contradictory failure cannot be projected as success', () => {
    const call = response({type:'function_call', name:'new.lookup', call_id:'op', arguments:'{}'});
    const output = {type:'function_call_output', call_id:'op', output:'ok'};
    const end = event({type:'task_complete', turn_id:'t'});
    const failure = item({type:'Extension', kind:'new.lookup', id:'op', args:{}, result:'ok', success:false});
    for (const rows of [[call, response({...output,output:null})], [failure, call, response(output)], [call, response(output), failure]]) {
        assert.ok(parseCodexRollout(jsonl([...head, ...rows, end])).turns[0]!.gaps.length);
    }
    assert.deepEqual(outputs(parse(call, response({...output,output:''}), end)).map(m => m.content), ['']);
});

test('Codex auxiliary rows before, inside and after a turn never become messages or file gaps', () => {
    const controls = [
        ...['dynamic_tools_updated', 'inter_agent_communication', 'inter_agent_communication_metadata'].map(type => ({ type, payload: { content: 'PRIVATE' } })),
        ...['verified_answer', 'accepted_file_audio', 'delivered_assistant_message'].map(type => ({type:'retained_context', payload:{type, answer:'PRIVATE'}})),
        ...['realtime_session_started', 'realtime_session_closed', 'frame', 'transcript_segment', 'bem_item_promoted', 'turn_input_accepted', 'session_input_saved']
            .map(type => ({type:'realtime_item', payload:{type, input:'PRIVATE'}})),
        event({type:'raw_response_completed', guardian:{parent_turn_id:'t', model:'PRIVATE'}}),
        event({type:'new_ui_notification', text:'PRIVATE'}),
        item({type:'Extension', kind:'ui.progress', id:'x', input:{}, output:'PRIVATE'}),
        item({type:'PlanProgress', id:'p', text:'PRIVATE'}),
    ];
    const snapshot = parseCodexRollout(jsonl([head[0]!, ...controls, head[1]!, ...controls,
        response({type:'message', id:'m', role:'assistant', content:'ok'}), event({type:'task_complete', turn_id:'t'}), ...controls]));
    assert.deepEqual(snapshot.gaps, []);
    assert.deepEqual(snapshot.turns.map(t => [t.gaps, t.records.length]), [[[], 1]]);
    assert.ok(snapshot.warnings?.length);
    assert.doesNotMatch(JSON.stringify(snapshot), /PRIVATE/);
});

test('optional identities are local, while malformed native identity and contradictory results block their own turn', () => {
    const turn = parse({ type:'turn_context', payload:{cwd:'/work'} }, response({type:'web_search_call', action:{}}),
        response({type:'image_generation_call',result:'PRIVATE'}), response({type:'local_shell_call',action:{}}),
        response({type:'function_call_output',name:'test',output:'PRIVATE'}), event({type:'turn_aborted'}));
    assert.equal(turn.status, 'interrupted');
    assert.deepEqual(turn.records, []);
    const call = response({type:'local_shell_call',call_id:'s',action:{type:'exec',command:['pwd']}});
    const out = response({type:'function_call_output',call_id:'s',output:'ok'});
    const end = event({type:'task_complete',turn_id:'t'});
    assert.equal(parse(call, out, end).records.length, 2);
    const other = parseCodexRollout(jsonl([head[0]!, event({type:'turn_aborted'}), head[1]!, call, out,
        response({...out.payload,output:'conflict'}), end, start('next'), response({type:'function_call_output',call_id:' ',output:'x'})]));
    assert.deepEqual(other.gaps, []);
    assert.match(other.turns.find(t => t.nativeTurnId === 't')!.gaps[0]!, /^tool_conflict/);
    assert.match(other.turns.find(t => t.nativeTurnId === 'next')!.gaps[0]!, /^tool_identity_missing/);
});

test('collaboration summaries deduplicate in all orders and only confirmed follow-ups require child execution', () => {
    for (const tool of ['send_message', 'followup_task', 'interrupt_agent', 'list_agents']) {
        const display = item({type:'CollabAgentToolCall', tool, id:'c', status:'completed', receiver_thread_ids:['worker'],
            prompt:'PRIVATE', agents_states:{worker:{completed:'PRIVATE'}}});
        const call = response({type:'function_call',call_id:'c',namespace:'collaboration',name:tool,arguments:'{"target":"worker","message":"PRIVATE"}'});
        const result = response({type:'function_call_output',call_id:'c',output:'{"agent_id":"worker","message":"PRIVATE"}'},25);
        for (const rows of [[display], [display, call, result], [call, display, result], [call, result, display], [result, call, display]]) {
            const turn = parse(...rows, event({type:'task_complete',turn_id:'t'}));
            assert.deepEqual(calls(turn).map(c => c.function.name), ['collaboration.' + tool]);
            assert.equal(outputs(turn).length, 1);
            assert.deepEqual(turn.expectedChildren, []);
            if (rows.length === 1) assert.doesNotMatch(JSON.stringify(turn), /PRIVATE/);
        }
        const interrupted = parse(item({type:'CollabAgentToolCall',tool,id:'c',status:'interrupted'}));
        assert.equal(outputs(interrupted)[0]?.status, 'interrupted');
        assert.deepEqual(interrupted.expectedChildren, []);
    }
    const follow = response({type:'function_call',name:'collaboration.followup_task',call_id:'f',arguments:'{"target":"worker"}'});
    const started = item({type:'SubAgentActivity',id:'f',kind:'started',agent_thread_id:'worker',agent_path:'/root/w'});
    for (const rows of [[follow,started],[started,follow]]) {
        const turn = parse(...rows, response({type:'function_call_output',call_id:'f',output:'ok'}));
        assert.deepEqual(turn.expectedChildren.map(c => [c.kind,c.agentId,c.status]), [['followup','worker','started']]);
        assert.equal(turn.records.length, 2);
    }
});

test('streamed exec updates have distinct native IDs, conflicting rewrites of the same result block', () => {
    const call = response({type:'custom_tool_call',name:'exec',call_id:'c',input:'run'});
    const first = response({type:'custom_tool_call_output',call_id:'c',id:'r1',output:'running'});
    const finish = response({type:'custom_tool_call_output',call_id:'c',id:'r2',output:'done'});
    const end = event({type:'task_complete',turn_id:'t'});
    assert.deepEqual(outputs(parse(call, first, finish, finish, end)).map(m => m.content), ['done']);
    const rewrite = response({...finish.payload,output:'different'});
    assert.match(parseCodexRollout(jsonl([...head,call,finish,rewrite,end])).turns[0]!.gaps[0]!, /^tool_conflict/);
});

test('a collaboration display cannot satisfy a missing native result or take another tool identity', () => {
    const call = response({type:'function_call',name:'send_message',call_id:'c',arguments:'{}'});
    const mirror = item({type:'CollabAgentToolCall',tool:'send_message',id:'c',status:'completed'});
    const end = event({type:'task_complete',turn_id:'t'});
    const bad = response({...call.payload,name:'other'});
    for (const rows of [[call,mirror], [bad,mirror], [mirror,bad]]) {
        const turn = parseCodexRollout(jsonl([...head,...rows,end])).turns[0]!;
        assert.match(turn.gaps[0]!, /tool_conflict|unresolved_tool_pair/);
    }
});

test('native wait and wait_agent aliases share the same collaboration display', () => {
    const display = item({ type:'CollabAgentToolCall', tool:'wait', id:'w', status:'completed' });
    for (const name of ['wait', 'wait_agent', 'multi_agent_v1.wait_agent']) {
        const turn = parse(response({type:'function_call',name,call_id:'w',arguments:'{}'}),display,
            response({type:'function_call_output',call_id:'w',output:'done'}),event({type:'task_complete',turn_id:'t'}));
        assert.deepEqual(calls(turn).map(c => c.function.name),[name]);
        assert.equal(outputs(turn).length,1);
    }
});
