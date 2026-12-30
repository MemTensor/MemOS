import test from 'node:test';
import assert from 'node:assert/strict';
import { apply, inject } from '../../src/adapters/deepseek-harness/extension/index.ts';
import type { AgentEvent, EventResult } from '../../src/adapters/types.ts';
import type { CreateIdentity } from '../../src/adapters/_shared/create-context.ts';
import type { Request } from '../../src/cli/run.ts';

for (const field of ['toolSet', 'toolStep']) test(field + ': DSH exposes memos and binds search to its admitted step, including across turns with identical call IDs', async () => {
  const handlers = new Map<string, (...args: any[]) => any>();
  let tool: any;
  let provider: any;
  let validToken = '';
  let projectBound = true;
  const searches: unknown[] = [];
  let failNextCapture = false;
  const send = Object.assign(async (event: AgentEvent): Promise<EventResult> => {
    if (failNextCapture && event.event === 'trace-available' && event.records?.length) {
      failNextCapture = false;
      throw new Error('temporary capture failure');
    }
    return { sessionId: 'local', conversationId: event.turnKey ?? null, overview: '', context: '' };
  }, {
    activation: async () => projectBound,
    createContext: async ({ event, turnKey }: CreateIdentity) => {
      if (event === 'turn-start') validToken = 'private:' + turnKey;
      return { createContext: validToken };
    },
  });
  const request: Request = async <T>(path: string, body: any) => {
    if (path === '/api/bind-context') return { context: body.context === validToken ? validToken : '' } as T;
    assert.equal(path, '/api/search');
    searches.push(body);
    return { ok: true, status: 'FOUND', data: { content: 'personal and project memory' }, error: null } as T;
  };
  const ctx = {
    on(name: string, fn: (...args: any[]) => any) { handlers.set(name, fn); return () => {}; },
    effect() {},
    systemPrompt: { context(value: any) { provider = value; return () => {}; } },
    tools: { register(definition: any) { tool = definition; return () => {}; } },
  };
  apply(ctx, {}, send, request);
  assert.ok(inject.includes('tools'), 'Cordis must supply the DSH tools service');
  assert.equal(tool?.name, 'memos');
  assert.deepEqual(Object.keys(tool.parameters.properties), ['args']);
  assert.ok(tool.output.schema);
  const session = { id: 's', header: { cwd: '/fixture' } };
  const agent = { session };
  const input = { args: ['search', 'question'] };
  const signal = new AbortController().signal;
  await handlers.get('agent/created')!({ agent, source: 'startup' });

  // The installed DSH loop resolves tools before assembling context, calls
  // pre-step, then executes with the same resolved set. Retried requests can
  // refresh the context provider without a toolSet.
  async function step(turn: number, ordinal: number, newInput: boolean) {
    const toolSet = { view: () => new Map([['memos', tool]]), dispose() {} };
    provider.text({ agent, [field]: toolSet, signal });
    const message = {
      id: 'user-' + turn, role: 'user', source: { kind: 'user' },
      content: [{ type: 'text', text: 'same question' }],
    };
    const messages = newInput ? [message] : [];
    await handlers.get('agent/pre-step')!({ agent, messages, turn, step: ordinal, signal },
      async () => ({ kind: 'enter', messages }));
    provider.text({ agent, signal });
    return toolSet;
  }
  function execute(toolSet: unknown, owner: typeof agent = agent, args: object = input) {
    return tool.execute(args, {
      agent: owner, [field]: toolSet, name: 'memos', callId: 'repeated', rootCallId: 'repeated',
      arguments: args, token: Symbol(), signal,
    });
  }

  const first = await step(1, 1, true);
  const result = await execute(first);
  assert.equal(result.status, 'FOUND');
  assert.deepEqual(searches, [{ context: 'private:user-1', query: 'question' }]);
  const projection = tool.output.render(input, result);
  assert.match(JSON.stringify(projection), /personal and project memory/);
  assert.doesNotMatch(JSON.stringify(projection), /private:user/);

  assert.equal((await execute(first, agent, { ...input, sessionId: 'foreign' })).status, 'INVALID_INPUT');
  assert.equal(searches.length, 1);

  // An asynchronous trace failure drops the bridge's latest context while the
  // original user turn remains live. A continuation still owns that turn.
  failNextCapture = true;
  handlers.get('session/event')!(session, {
    type: 'assistant/message', seq: 10, time: Date.now(),
    data: { turn: 1, step: 1, message: { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'answer' }] } },
  });
  await handlers.get('session/flush')!(session);
  assert.equal(failNextCapture, false);
  const continuation = await step(1, 2, false);
  assert.equal((await execute(continuation)).status, 'FOUND');
  assert.deepEqual(searches[1], { context: 'private:user-1', query: 'question' });
  const second = await step(2, 1, true);
  for (const unknown of [first, continuation, {}, undefined]) {
    assert.equal((await execute(unknown)).status, 'CONTEXT_MISSING');
  }
  assert.equal((await execute(second, { session })).status, 'CONTEXT_MISSING');
  assert.equal(searches.length, 2);
  assert.equal((await execute(second)).status, 'FOUND');
  assert.deepEqual(searches[2], { context: 'private:user-2', query: 'question' });
  validToken = '';
  assert.equal((await execute(second)).status, 'CONTEXT_MISSING');
  assert.equal(searches.length, 3);

  projectBound = false;
  const unbound = await step(3, 1, true);
  assert.equal((await execute(unbound)).status, 'FOUND');
  assert.deepEqual(searches[3], { context: 'private:user-3', query: 'question' });

  handlers.get('session/event')!(session, { type: 'turn/end', seq: 30, time: Date.now(), data: { turn: 3 } });
  assert.equal((await execute(unbound)).status, 'CONTEXT_MISSING');
  await handlers.get('session/flush')!(session);
  const finalStep = await step(4, 1, true);
  handlers.get('session/disposed')!(session);
  assert.equal((await execute(finalStep)).status, 'CONTEXT_MISSING');
  assert.equal(searches.length, 4);
});

test('DSH refreshes a new turn after a cached health failure and recovers its timestamped user event only while active', async t => {
  const oldUrl = process.env.MEMOS_PM_URL;
  process.env.MEMOS_PM_URL = 'http://127.0.0.1:1';
  t.after(() => { if (oldUrl === undefined) delete process.env.MEMOS_PM_URL; else process.env.MEMOS_PM_URL = oldUrl; });
  const { LOCAL_API_VERSION } = await import('../../src/runtime/revision.ts');
  const handlers = new Map<string, (...args: any[]) => any>();
  const events: AgentEvent[] = [];
  const session = { id: 's', header: { cwd: '/fixture' } }, agent = { session };
  let provider: any, failHealth = false, activation = 'active';
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    const path = new URL(url).pathname;
    const input = JSON.parse(String(options.body ?? '{}'));
    if (path === '/api/health') {
      if (failHealth) { failHealth = false; throw new Error('busy'); }
      return Response.json({ service: 'memos-project-memory-plugin', apiVersion: LOCAL_API_VERSION });
    }
    if (path === '/api/create-context') {
      if (input.event === 'turn-end' && input.turnKey === 'u1') failHealth = true;
      return Response.json({ createContext: 'native-' + input.turnKey, mcpContext: 'mcp-' + input.turnKey });
    }
    if (path === '/api/activation') {
      if (activation === 'offline') throw new Error('offline');
      return Response.json({ active: activation === 'active' });
    }
    assert.equal(path, '/api/events');
    events.push(input);
    return Response.json({ sessionId: 'local', conversationId: input.turnKey, overview: '', context: '' });
  });
  apply({ on(name, fn) { handlers.set(name, fn); return () => {}; }, effect() {},
    systemPrompt: { context(value) { provider = value; return () => {}; } },
    tools: { register() { return () => {}; } } });
  const emit = (type: string, data: any, time = Date.now()) => handlers.get('session/event')!(session, { type, data, time, seq: time });
  const flush = () => handlers.get('session/flush')!(session);
  const user = (turn: number) => ({ id: 'u' + turn, source: {kind: 'user'}, role: 'user', content: 'question' });
  async function start(turn: number) {
    const toolSet = {};
    provider.text({ agent, toolSet });
    await handlers.get('agent/pre-step')!({ agent, turn, messages: [user(turn)] }, async () => ({}));
    return handlers.get('memos/mcp-context')!({ agent, toolSet });
  }
  assert.equal(await start(1), 'mcp-u1');
  emit('turn/end', { turn: 1 });
  assert.equal(await start(2), 'mcp-u2');
  assert.equal(events.filter(e => e.event === 'turn-start' && e.turnKey === 'u2').length, 1);
  for (const turn of [3, 4, 5]) {
    activation = 'offline';
    await start(turn);
    const time = Date.now() - 100;
    emit('user/message', user(turn), time);
    await flush();
    if (turn === 5) {
      // A later turn cannot inherit an event awaiting activation.
      activation = 'active';
      assert.equal(await start(6), 'mcp-u6');
    } else if (turn === 4) {
      activation = 'inactive';
      emit('assistant/message', { message: { role: 'assistant', id: 'ignored', content: 'ignored' } });
      await flush();
    }
    activation = 'active';
    const current = turn === 5 ? 6 : turn;
    emit('assistant/message', { message: { role: 'assistant', id: 'a' + current, content: 'answer' } });
    emit('turn/end', { turn: current });
    await flush();
    const recovered = events.flatMap(e => e.records ?? []).filter(r => r.sourceId === 'message:u' + turn);
    assert.equal(recovered.length, turn === 3 ? 1 : 0);
    if (turn === 3) {
      assert.equal(recovered[0].nativeTurnId, 'u3');
      assert.equal(recovered[0].message?.chat_time, new Date(time).toISOString());
    }
  }
});
