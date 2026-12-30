import test from 'node:test';
import assert from 'node:assert/strict';
import { apply } from '../../src/adapters/deepseek-harness/extension/index.ts';
import { hostShellCommand } from '../../src/adapters/_shared/shell.ts';
import { ShellCalls } from '../../src/server/shell-calls.ts';
import type { AgentEvent } from '../../src/adapters/types.ts';
import type { Request } from '../../src/cli/run.ts';

for (const field of ['toolSet', 'toolStep']) test(field + ': DSH Bash binds a one-use receipt to the admitted execution, session, literal args and turn', async t => {
  const handlers = new Map<string, (...args: any[]) => any>();
  let provider: any, contributor: any, current = 'u1';
  const agent = { session: { id: 'session-a', header: { cwd: '/project' } } };
  const calls = new ShellCalls(async input => ({
    context: input.agentType === 'deepseek-harness' && input.nativeSessionId === agent.session.id &&
      input.nativeTurnId === current ? 'private-' + current : '',
  }));
  t.after(() => calls.clear());
  const searches: unknown[] = [];
  const request: Request = async <T>(path: string, body: any) => {
    if (path === '/api/shell-call') return await calls.register(body) as T;
    if (path === '/api/shell-call/end') return calls.end(body) as T;
    if (path === '/api/shell-context') return await calls.redeem(body) as T;
    if (path === '/api/bind-context') return {context: body.context} as T;
    assert.equal(path, '/api/search');
    searches.push(body);
    return {ok:true, status:'FOUND', data:{content:'hit'}, error:null} as T;
  };
  const ctx = {
    on(name: string, handler: (...args: any[]) => any) { handlers.set(name, handler); return () => {}; },
    effect() {}, tools: {register() { return () => {}; }},
    systemPrompt: {context(value: any) { provider = value; return () => {}; }},
    inject(keys: string[], setup: (scope: any) => void) {
      assert.deepEqual(keys, ['shellEnv']);
      setup({on: this.on, shellEnv: {register(value: any) { contributor = value; }}});
    },
  };
  apply(ctx, {}, Object.assign(async (event: AgentEvent) => ({
    sessionId:'local', conversationId:event.turnKey ?? null, overview:'', context:'',
  }), {createContext: async () => ({createContext:'private-' + current})}), request);
  assert.ok(contributor);
  const args = ['search', '如何检查代码中的敏感信息', '--format', 'json'];
  const command = "memos search '如何检查代码中的敏感信息' --format json";
  async function step(turn: number) {
    const toolSet = {};
    provider.text({agent, [field]:toolSet});
    await handlers.get('agent/pre-step')!({agent, turn, messages:[{role:'user',id:current,source:{kind:'user'},content:'q'}]}, async () => ({}));
    return {agent, [field]:toolSet, token:Symbol(), name:'bash', arguments:{command}, signal:new AbortController().signal};
  }
  const execute = (exec: any, fn: () => Promise<void>) => handlers.get('tools/execute')!(exec, fn);
  const first = await step(1);
  const env = (exec: any) => ({DSH_SESSION_ID:'session-a', DSH_SHELL:'1', ...contributor.resolve(exec)});
  await execute(first, async () => {
    const shell = env(first);
    assert.ok(shell.DSH_MEMOS_CALL_ID);
    assert.doesNotMatch(JSON.stringify(shell), /private-|u1/);
    assert.deepEqual(contributor.resolve({...first,token:Symbol()}), {});
    for (const other of [{DSH_SESSION_ID:'session-b'}, {CODEX_THREAD_ID:'foreign'}, {MEMOS_PM_BIND_CONTEXT:'foreign'}])
      assert.equal((await hostShellCommand(args, {...shell,...other}, request))?.status, 'CONTEXT_MISSING');
    assert.equal((await hostShellCommand(['search','other'], shell, request))?.status, 'CONTEXT_MISSING');
    assert.equal((await hostShellCommand(args, shell, request))?.status, 'FOUND');
    assert.equal((await hostShellCommand(args, shell, request))?.status, 'CONTEXT_MISSING');
  });
  assert.deepEqual(contributor.resolve(first), {});
  current = 'u2';
  const second = await step(2);
  for (const invalid of [first, {...second,toolSet:{},toolStep:{}}, {...second,agent:{session:agent.session}}, {...second,arguments:{command:command+' | cat'}},
    {...second,arguments:{command:'env'}}, {...second,name:'other'}])
    await execute(invalid, async () => assert.deepEqual(contributor.resolve(invalid), {}));
  let unused: NodeJS.ProcessEnv = {};
  await execute(second, async () => { unused = env(second); assert.ok(unused.DSH_MEMOS_CALL_ID); });
  assert.equal((await hostShellCommand(args, unused, request))?.status, 'CONTEXT_MISSING');
  const cancelled = {...second, token:Symbol()};
  await assert.rejects(execute(cancelled, async () => {
    unused = env(cancelled);
    assert.ok(unused.DSH_MEMOS_CALL_ID);
    throw new Error('cancelled');
  }), /cancelled/);
  assert.deepEqual(contributor.resolve(cancelled), {});
  assert.equal((await hostShellCommand(args, unused, request))?.status, 'CONTEXT_MISSING');
  const stale = {...second,token:Symbol()};
  await execute(stale, async () => {
    current = 'u3';
    assert.equal((await hostShellCommand(args, env(stale), request))?.status, 'CONTEXT_MISSING');
  });
  assert.deepEqual(searches, [{context:'private-u1',query:args[1]}]);
});
