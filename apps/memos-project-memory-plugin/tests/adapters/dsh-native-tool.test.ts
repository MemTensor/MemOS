import test from 'node:test';
import assert from 'node:assert/strict';
import { apply, inject } from '../../src/adapters/deepseek-harness/extension/index.ts';
import type { AgentEvent, EventResult } from '../../src/adapters/types.ts';
import type { CreateIdentity } from '../../src/adapters/_shared/create-context.ts';
import type { Request } from '../../src/cli/run.ts';

test('DSH exposes memos and binds search to its admitted step, including across turns with identical call IDs', async () => {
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
    provider.text({ agent, toolSet, signal });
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
      agent: owner, toolSet, name: 'memos', callId: 'repeated', rootCallId: 'repeated',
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
