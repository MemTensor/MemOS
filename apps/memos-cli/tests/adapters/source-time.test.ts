import test from 'node:test';
import assert from 'node:assert/strict';
import { captureEvent } from '../../src/adapters/_shared/transcript.ts';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { captureRecords } from '../../src/adapters/opencode-v1/extension/capture.ts';
import { Store } from '../helpers/configured-service.ts';
import { createHooks } from '../../src/adapters/opencode-v1/extension/index.ts';
import { Store as ProductionStore } from '../../src/storage/store.ts';
import { type AgentEvent, type EventResult } from '../../src/adapters/types.ts';

// trace-time
{
  test('a callback receipt admits a live message without inventing a source clock', t => {
      const store = new Store(':memory:');
      t.after(() => store.close());
      const message = {role:'user',content:'fixture'};
      const receipt = captureEvent({});
      const record = normalizeTaskTrace('cline-cli', {sourceId:'u',raw:receipt,message})!;
      assert.equal(record.message?.chat_time,undefined);
      assert.ok(store.memory.recordTime(record.raw));
      const timestamp = '2026-01-04T03:02:01.000Z';
      const native = normalizeTaskTrace('cline-cli', {sourceId:'v',raw:captureEvent({createdAt:timestamp}),message})!;
      assert.equal(native.message?.chat_time,timestamp);
      const wrapper = normalizeTaskTrace('cline-cli',{sourceId:'w',raw:captureEvent({chat_time:timestamp}),message})!;
      assert.equal(wrapper.message?.chat_time,timestamp);
      assert.notEqual(store.memory.recordTime(wrapper.raw),timestamp);
  });

  test('OpenCode keeps the native clock distinct from callback receipt across projection', () => {
      const project = (info: Record<string,unknown>) => normalizeTaskTrace('opencode-v1',
          captureRecords(captureEvent({id:'u',role:'user',...info}),'fixture','turn')[0]!)!;
      assert.equal(project({}).message?.chat_time,undefined);
      const separateTools = captureRecords(captureEvent({id:'a',role:'assistant',timestamp:'2026-01-01'}),
          [{type:'tool',callID:'call',tool:'Read',state:{status:'completed',input:{},output:'result'}}],'turn');
      assert.deepEqual(separateTools.map(record => record.message?.chat_time),[undefined,undefined]);
      assert.equal(project({time:{created:1760000000000}}).message?.chat_time,new Date(1760000000000).toISOString());
  });
}

// opencode-capture
{
  function transport() {
    const send = Object.assign(async (event: AgentEvent): Promise<EventResult> => {
      return { sessionId: event.nativeSessionId, conversationId: event.turnKey ?? null,
        overview: '项目资料', context: '项目资料',
        overviewDelivered: false };
    }, { activation: async () => true });
    return { send };
  }

  test('OpenCode V1 filters before SQLite and uploads task content with source metadata', async () => {
    const store = new ProductionStore(':memory:');
    try {
      const session = store.registerSession({ agentType: 'opencode-v1', nativeSessionId: 's', cwd: '/test' });
      const t = transport();
      const send = Object.assign(async (event: AgentEvent) => {
        if (event.event === 'turn-start') store.startTurn(session.id, event.turnKey!);
        store.capture(session.id, event.records ?? []);
        if (event.event === 'turn-end') store.finalizeTurn(session.id, event.turnKey);
        return t.send(event);
      }, { activation: t.send.activation });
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
}
