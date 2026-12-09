import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHooks } from '../../src/adapters/opencode-v1/extension/index.ts';
import { Store } from '../../src/storage/store.ts';
import type { AgentEvent, EventResult } from '../../src/adapters/types.ts';
import { captureBridge, captureRecords } from '../../src/adapters/opencode-v1/extension/capture.ts';

function transport() {
  const delivered: string[] = [];
  const send = Object.assign(async (event: AgentEvent): Promise<EventResult> => {
    return { sessionId: event.nativeSessionId, conversationId: event.turnKey ?? null,
      overview: '项目资料', identifiers: `IDS ${event.turnKey}`, context: `项目资料\nIDS ${event.turnKey}`,
      overviewDelivered: delivered.includes(event.nativeSessionId) };
  }, { activation: async () => true, delivered: async (session: string) => { delivered.push(session); } });
  return { send };
}

for (const agent of ['opencode-v1', 'opencode-v2', 'kilo-cli']) {
  test(`${agent} preserves all Skill arguments and results in storage and upload`, async () => {
    const store = new Store(':memory:');
    try {
      const session = store.registerSession({ agentType: agent, nativeSessionId: 's', cwd: '/test' });
      const send = async (event: AgentEvent): Promise<EventResult> => {
        if (event.event === 'turn-start') store.startTurn(session.id, event.turnKey!);
        store.capture(session.id, event.records ?? []);
        if (event.event === 'turn-end') store.finalizeTurn(session.id, event.turnKey);
        return { sessionId: session.id, conversationId: event.turnKey ?? null, context: '', overview: '', identifiers: '' };
      };
      const { bridge } = captureBridge(agent, '/test', send);
      await bridge.turn('s', 'u', captureRecords({ id: 'u', role: 'user' }, 'question', 'u'));
      const path = '/fixture/.agents/skills/memos-project-memory/SKILL.md';
      const cases = [
        { id: 'owned', tool: 'skill', input: { name: 'memos-project-memory', extra: 'original argument' }, output: 'MEMOS_NATIVE_BODY' },
        { id: 'external', tool: 'skill', input: { name: 'third-party', extra: 'preserve me' }, output: 'THIRD_PARTY_BODY' },
        { id: 'read', tool: 'read', input: { filePath: path }, output: 'MEMOS_FILE_BODY' },
        { id: 'shell', tool: 'bash', input: { command: `cat ${path} && pwd` }, output: 'MEMOS_SHELL_BODY\n/project' },
        { id: 'failed', tool: 'read', input: { filePath: path }, error: 'ENOENT' },
        { id: 'empty', tool: 'read', input: { filePath: path }, output: '' },
        { id: 'external-read', tool: 'read', input: { filePath: '/fixture/.agents/skills/third-party/SKILL.md' }, output: 'EXTERNAL_FILE_BODY' },
        { id: 'business', tool: 'bash', input: { command: 'pwd' }, output: '/project' },
      ];
      const records = captureRecords({ id: 'a', role: 'assistant' }, cases.map(item => ({
        type: 'tool', callID: item.id, tool: item.tool,
        state: { status: item.error ? 'error' : 'completed', input: item.input, output: item.output, error: item.error },
      })), 'u');
      for (const record of records) await bridge.trace('s', record.raw, record.sourceId, record.message, 'u');
      await bridge.dispatch('s', 'turn-end', undefined, 'u');
      const rows = store.rows('SELECT raw,message FROM traces ORDER BY id');
      const local = rows.map(row => JSON.parse(String(row.message)));
      for (const item of cases) {
        assert.equal(local.find(message => message.tool_calls?.[0]?.id === item.id)?.tool_calls[0].function.arguments, JSON.stringify(item.input));
        assert.equal(local.find(message => message.tool_call_id === item.id)?.content, item.error ?? item.output);
      }
      assert.match(JSON.stringify(rows), /MEMOS_NATIVE_BODY/);
      const uploaded = store.batches().flatMap(batch => batch.messages);
      assert.deepEqual(uploaded.flatMap(message => message.tool_calls?.map((call: any) => call.id) ?? []), cases.map(item => item.id));
      assert.deepEqual(uploaded.filter(message => message.role === 'tool').map(message => message.content), cases.map(item => item.error ? JSON.stringify({ is_error: true, content: item.error }) : item.output));
      assert.deepEqual(store.rows('SELECT raw,message FROM traces ORDER BY id'), rows);
    } finally { store.close(); }
  });
}

test('OpenCode V1 filters before SQLite and uploads task content with source metadata', async () => {
  const store = new Store(':memory:');
  try {
    const session = store.registerSession({ agentType: 'opencode-v1', nativeSessionId: 's', cwd: '/test' });
    const t = transport();
    const send = Object.assign(async (event: AgentEvent) => {
      if (event.event === 'turn-start') store.startTurn(session.id, event.turnKey!);
      store.capture(session.id, event.records ?? []);
      if (event.event === 'turn-end') store.finalizeTurn(session.id, event.turnKey);
      return t.send(event);
    }, { activation: t.send.activation, delivered: t.send.delivered });
    const user = { info: { id: 'u', role: 'user', time: { created: 1000 } }, parts: [
      { type: 'text', text: '问题中正常提到 system prompt，不能误删' },
      { type: 'text', text: 'INJECTED CONTEXT', synthetic: true },
      { type: 'tool-catalog', content: 'TOOL CATALOG' },
    ] };
    const records = [user, { info: { id: 'a', parentID: 'u', role: 'assistant', tokens: { total: 123 }, system: 'SYSTEM SECRET', time: { created: 2000, completed: 3000 } }, parts: [
      { type: 'step-start', snapshot: 'SNAPSHOT' },
      { type: 'tool', callID: 'call', tool: 'bash', state: { status: 'completed', time: {start: 2050,end: 2100}, input: { command: 'pwd' }, output: 'tool-catalog is legitimate tool output', metadata: { secret: 'TOOL METADATA' } } },
      { id: 'text', type: 'text', text: 'answer' },
      { type: 'step-finish', tokens: { total: 123 } },
    ] }];
    const hooks = await createHooks({ directory: '/test', client: { session: { messages: async () => ({ data: records }) } } }, send);
    await hooks['chat.message']({ sessionID: 's' }, { message: user.info, parts: user.parts });
    await hooks.event({ event: { type: 'message.updated', properties: { info: records[1]!.info } } });
    await hooks['tool.execute.after']({ sessionID: 's', callID: 'call', tool: 'bash', args: { command: 'pwd' } }, { output: 'tool-catalog is legitimate tool output', metadata: { secret: 'TOOL METADATA' } });
    await hooks.event({ event: { type: 'session.idle', properties: { sessionID: 's' } } });
    await hooks.event({ event: { type: 'session.idle', properties: { sessionID: 's' } } });
    const rows = store.rows('SELECT raw,message FROM traces ORDER BY id');
    const messages = rows.map(row => JSON.parse(String(row.message)));
    const taskFields = (message: any) => ({ role: message.role, content: message.content, ...(message.tool_calls ? { tool_calls: message.tool_calls } : {}), ...(message.tool_call_id ? { tool_call_id: message.tool_call_id } : {}) });
    assert.deepEqual(messages.map(taskFields), [
      { role: 'user', content: user.parts[0]!.text },
      { role: 'assistant', content: '', tool_calls: [{ id: 'call', type: 'function', function: { name: 'bash', arguments: '{"command":"pwd"}' } }] },
      { role: 'tool', content: 'tool-catalog is legitimate tool output', tool_call_id: 'call' },
      { role: 'assistant', content: 'answer' },
    ]);
    assert.equal(messages[0].id, 'u'); assert.equal(messages[3].id, 'a:part:text:text');
    assert.equal(messages[0].chat_time, '1970-01-01T00:16:40.000Z');
    assert.equal(messages[3].chat_time, '1970-01-01T00:33:20.000Z');
    assert.deepEqual(messages.slice(1,3).map(message => message.chat_time), ['1970-01-01T00:34:10.000Z','1970-01-01T00:35:00.000Z']);
    const uploaded = store.batches()[0]!.messages;
    assert.deepEqual(uploaded.map(taskFields), messages.map(taskFields));
    assert.deepEqual(uploaded.map(message => message.chat_time), messages.map(message => message.chat_time));
    for (const message of uploaded) assert.equal(typeof message.id, 'string');
    assert.doesNotMatch(JSON.stringify(rows), /INJECTED CONTEXT|TOOL CATALOG|SYSTEM SECRET|SNAPSHOT|step-start|step-finish|tokens|TOOL METADATA/);
    assert.deepEqual(store.rows('SELECT raw,message FROM traces ORDER BY id'), rows);
  } finally { store.close(); }
});
