import test from 'node:test';
import assert from 'node:assert/strict';
import { createHooks } from '../../src/adapters/opencode-v1/extension/index.ts';
import { createPlugin as openCodeV2 } from '../../src/adapters/opencode-v2/extension/index.ts';
import piExtension from '../../src/adapters/pi/extension/index.ts';
import { apply } from '../../src/adapters/deepseek-harness/extension/index.ts';
import { type AgentEvent, type EventResult } from '../../src/adapters/types.ts';
import { Bridge, type Send } from '../../src/adapters/opencode-v1/extension/bridge.ts';
import { withDeadline } from '../../src/adapters/_shared/deadline.ts';
import { createPlugin } from '../../src/adapters/cline-cli/extension/index.ts';

// native-retrieval
{
  const query = '  用户本轮输入\n保留原文  ';
  const content = '个人记忆\nPERSONAL_RESULT\n\n项目记忆\nPROJECT_RESULT';
  function transport() {
    const events: AgentEvent[] = [];
    const send = Object.assign(async (event: AgentEvent): Promise<EventResult> => {
      events.push(event);
      return { sessionId: event.nativeSessionId, conversationId: event.turnKey ?? null,
        overview: 'OLD_OVERVIEW', overviewDelivered: true,
        context: 'OLD_OVERVIEW',
        ...(event.event === 'turn-start' ? { retrieval: { status: 'FOUND', content } } : {}) } as EventResult;
    }, { activation: async () => true });
    return { events, send };
  }
  const user = (id: string) => ({ id, role: 'user', content: query, source: { kind: 'user' }, timestamp: '2026-12-10T04:00:00.000Z' });
  function checkContext(text: string) {
    assert.match(text, /MemOS usage guidance/);
    assert.equal(text.split('MemOS usage guidance').length-1,1);
    assert.ok(text.endsWith(content),'returned recall remains verbatim');
    assert.match(text, /PERSONAL_RESULT/);
    assert.match(text, /PROJECT_RESULT/);
    assert.doesNotMatch(text, /OLD_OVERVIEW/);
  }

  for (const agent of ['opencode-v1']) test(`${agent}: submits original user text and retains results through tool callbacks`, async () => {
    const t = transport();
    const hooks = await createHooks({ directory: '/fixture' }, t.send, agent);
    const parts = [{ type: 'text', text: query }, { type: 'text', text: 'IGNORE_INJECTION', synthetic: true }];
    await hooks['chat.message']({ sessionID: 's' }, { message: user('u1'), parts });
    assert.equal((t.events.at(-1) as any).userInput, query);
    const first = { system: [] as string[] };
    await hooks['experimental.chat.system.transform']({ sessionID: 's' }, first);
    checkContext(first.system.join('\n'));
    await hooks['experimental.chat.system.transform']({ sessionID: 's' }, first);
    assert.equal(first.system.length, 1);
    await hooks['tool.execute.after']({ sessionID: 's', callID: 'call', tool: 'bash', args: {} }, { output: 'TOOL_OUTPUT' });
    const next = { system: [] as string[] };
    await hooks['experimental.chat.system.transform']({ sessionID: 's' }, next);
    checkContext(next.system.join('\n'));
    assert.equal(t.events.filter(event => (event as any).userInput !== undefined).length, 1);
  });

  test('OpenCode v2: prompt supplies query and context uses native text objects', async () => {
    const t = transport(), callbacks = new Map<string, (input: any) => any>();
    const cleanup = await openCodeV2(t.send).setup({ location: { directory: '/fixture' },
      session: { async hook(name, fn) { callbacks.set(name, fn); return { async dispose() {} }; } },
      event: { async *subscribe() {} } });
    try {
      await callbacks.get('prompt')!({ sessionID: 's', messageID: 'u', prompt: [{ type: 'text', text: query }] });
      assert.equal((t.events.at(-1) as any).userInput, query);
      const input = { sessionID: 's', system: [] as any[] };
      await callbacks.get('context')!(input);
      assert.equal(input.system[0].type, 'text'); checkContext(input.system[0].text);
    } finally { await cleanup(); }
  });

  test('Pi: stores input text and injects both results every user turn, ignoring extension input', async () => {
    const t = transport(), callbacks = new Map<string, (event: any, ctx: any) => any>();
    piExtension({ on(name, fn) { callbacks.set(name, fn); } }, t.send);
    const ctx = { cwd: '/fixture', sessionManager: { getSessionId: () => 's', getEntries: () => [] } };
    for (const text of [query, 'next question']) {
      await callbacks.get('input')!({ source: 'interactive', text }, ctx);
      const result = await callbacks.get('before_agent_start')!({}, ctx);
      assert.equal((t.events.at(-1) as any).userInput, text);
      checkContext(result.message.content);
      assert.equal(result.message.customType, 'memos-project-memory');
    }
    const before = t.events.length;
    await callbacks.get('input')!({ source: 'extension', text: 'injected' }, ctx);
    assert.equal(await callbacks.get('before_agent_start')!({}, ctx), undefined);
    assert.equal(t.events.length, before);
  });

  test('DSH: prepares retrieval before next(), reuses it for tool steps and never inserts an overview message', async () => {
    const t = transport(), handlers = new Map<string, (...args: any[]) => any>();
    let provider: any;
    apply({ tools: { register() { return () => {}; } }, on(name, fn) { handlers.set(name, fn); return () => {}; }, effect() {},
      systemPrompt: { context(value) { provider = value; return () => {}; } } }, {}, t.send);
    const session = { id: 's', header: { cwd: '/fixture' } }, agent = { session };
    const next = async () => { checkContext(provider.text({ agent })); return { kind: 'enter', messages: [] }; };
    const messages = [{ ...user('old'), content: 'HISTORY' }, user('u')];
    const first = await handlers.get('agent/pre-step')!({ agent, messages }, next);
    assert.equal((t.events.at(-1) as any).userInput, query);
    assert.deepEqual(first.messages, []);
    await handlers.get('agent/pre-step')!({ agent, messages }, next);
    await handlers.get('agent/pre-step')!({ agent, messages: [] }, next);
    assert.equal(t.events.filter(event => event.event === 'turn-start').length, 1);
  });
}

// native-retrieval-edge
{
  function result(event: AgentEvent, content = 'CURRENT_MEMORY'): EventResult {
    return {
      sessionId: 'local-session', conversationId: event.turnKey ?? null,
      overview: '', context: '',
      retrieval: { status: content ? 'FOUND' : 'EMPTY', content },
    };
  }

  test('Bridge recovers its serialized queue after a rejected request', async () => {
    let attempts = 0;
    const send: Send = async event => {
      if (++attempts === 1) throw new Error('temporary local service failure');
      return result(event);
    };
    const bridge = new Bridge('pi', '/fixture', send);
    await assert.rejects(bridge.turn('native', 'u1', [], 'first question'), /temporary/);
    await bridge.turn('native', 'u2', [], 'second question');
    assert.equal(attempts, 2);
    assert.match(bridge.context('native'), /CURRENT_MEMORY/);
    assert.doesNotMatch(bridge.context('native'), /IDS/);
  });

  test('a timer firing before the wall-clock deadline cannot publish a timeout before the bridge expires', async t => {
    t.mock.timers.enable({apis:['setTimeout']});
    let now=100, timedOut=false;
    t.mock.method(Date,'now',()=>now);
    const result=withDeadline(115,()=>new Promise<void>(()=>{})).catch(error=>{ timedOut=error.name==='TimeoutError'; });
    now=114;
    t.mock.timers.tick(15);
    await new Promise<void>(resolve=>setImmediate(resolve));
    assert.equal(timedOut,false);
    now=115;
    t.mock.timers.tick(1);
    await result;
    assert.equal(timedOut,true);
  });

  test('Bridge bounds a full operation and never publishes a late result after timeout', async () => {
    let release!: () => void;
    const waiting=new Promise<void>(resolve=>{release=resolve;});
    const bridge=new Bridge('pi','/fixture',async event=>{
      if(event.turnKey==='old')await waiting;
      return result(event,event.turnKey==='old'?'LATE_MEMORY':'CURRENT_MEMORY');
    });
    await assert.rejects(withDeadline(Date.now()+15,()=>bridge.turn('native','old',[],'old input')), {name:'TimeoutError'});
    release();
    await new Promise(resolve=>setTimeout(resolve,5));
    assert.doesNotMatch(bridge.context('native'),/LATE_MEMORY/);
    await bridge.turn('native','next',[],'next input');
    assert.match(bridge.context('native'),/CURRENT_MEMORY/);
  });

  test('Bridge includes queue waiting in the deadline and never starts an expired queued call', async () => {
    let release!: () => void;
    const waiting=new Promise<void>(resolve=>{release=resolve;}),called:string[]=[];
    const bridge=new Bridge('pi','/fixture',async event=>{
      called.push(event.turnKey!);
      if(event.turnKey==='first')await waiting;
      return result(event);
    });
    const first=bridge.turn('native','first',[],'first input');
    await new Promise(resolve=>setTimeout(resolve,1));
    await assert.rejects(withDeadline(Date.now()+15,()=>bridge.turn('native','expired',[],'expired input')), {name:'TimeoutError'});
    release();await first;
    await new Promise(resolve=>setTimeout(resolve,5));
    assert.deepEqual(called,['first']);
    assert.equal(bridge.turns.get('native'),'first','an expired queued turn never becomes the active source identity');
  });
}

// cline-user-turn
{
  function fixture() {
    const events: AgentEvent[] = [];
    const send = Object.assign(async (event: AgentEvent): Promise<EventResult> => {
      events.push(event);
      return { sessionId: 'local', conversationId: event.turnKey ?? null, overview: '', context: '',
        retrieval: { status: 'FOUND', content: '个人记忆\nPERSONAL\n\n项目记忆\nPROJECT' } };
    }, { activation: async () => true });
    const plugin = createPlugin(send);
    plugin.setup({}, { session: { sessionId: 'native' }, cwd: '/fixture' });
    return { plugin, events };
  }
  const user = (id = 'u1', text = '  original input\nline 2  ') => ({ id, role: 'user', content: [{ type: 'text', text }], timestamp: '2026-12-10T06:00:00.123Z' });
  const hook = (text: string) => ({ id: 'host-hook', role: 'user', content: [{ type: 'text', text }], metadata: { userRunSpan: 0, displayRole: 'system' } });

  test('Cline continuation keeps the real user identity and never queries or captures prior hook context', async () => {
    const { plugin, events } = fixture();
    const first = { agentId: 'a', runId: 'run-1', messages: [user()] };
    const initial = await plugin.hooks.beforeRun({ snapshot: first });
    assert.match(initial.appendContext!, /PERSONAL/);
    assert.match(initial.appendContext!, /PROJECT/);
    await plugin.hooks.beforeModel({ snapshot: first });
    assert.equal(events.at(-1)!.event, 'trace-available');
    assert.equal(events.at(-1)!.userInput, undefined);
    const continued = { ...first, runId: 'run-2', messages: [user(), hook(`<hook_context source="RunStart">\n${initial.appendContext}\n</hook_context>`)] };
    const next = await plugin.hooks.beforeRun({ snapshot: continued });
    const starts = events.filter(event => event.event === 'turn-start');
    assert.equal(starts.length, 1);
    assert.equal(starts[0]!.turnKey, 'u1');
    assert.equal(starts[0]!.userInput, '  original input\nline 2  ');
    assert.equal(next.appendContext, undefined);
    const answer = { id: 'a2', role: 'assistant', content: [{ type: 'text', text: 'continued answer' }], timestamp: '2026-12-10T06:00:02.000Z' };
    await plugin.hooks.afterModel({ snapshot: continued, assistantMessage: answer });
    await plugin.hooks.afterTool({ snapshot: continued, toolCall: { toolCallId: 'call', name: 'bash', arguments: { command: 'pwd' } }, result: { content: '/fixture', timestamp: '2026-12-10T06:00:02.100Z' } });
    await plugin.hooks.afterRun({ snapshot: continued, result: { messages: [...continued.messages, answer] } });
    assert.ok(events.filter(event => !['session-start','turn-start'].includes(event.event)).every(event => event.turnKey === 'u1'));
    assert.ok(events.flatMap(event => event.records ?? []).every(record => !JSON.stringify(record).includes('host-hook')));
  });

  test('Cline ignores a compaction summary with a positive run span and no display role', async () => {
    const {plugin,events}=fixture();
    const summary={...user('summary','internal context'),metadata:{kind:'compaction_summary',userRunSpan:1}};
    await plugin.hooks.beforeRun({snapshot:{agentId:'a',runId:'r',messages:[user(),summary]}});
    assert.deepEqual(events.filter(e=>e.event==='turn-start').map(e=>e.turnKey),['u1']);
    assert.doesNotMatch(JSON.stringify(events),/internal context/);
  });

  test('Cline searches identical text again when its user message identity changes', async () => {
    const { plugin, events } = fixture();
    for (const id of ['u1', 'u2']) await plugin.hooks.beforeRun({ snapshot: { agentId: 'a', runId: `run-${id}`, messages: [user(id, 'same question')] } });
    assert.deepEqual(events.filter(event => event.event === 'turn-start').map(event => [event.turnKey, event.userInput]), [['u1', 'same question'], ['u2', 'same question']]);
  });

  test('Cline rejects a latest genuine user without an identity instead of falling back to an older input', async () => {
    const { plugin, events } = fixture();
    const latest: any = user('unknown', 'latest'); delete latest.id;
    const result = await plugin.hooks.beforeRun({ snapshot: { agentId: 'a', runId: 'run', messages: [user(), latest] } });
    assert.deepEqual(result, {});
    assert.equal(events.length, 0);
  });

  test('Cline reload may reprepare a reliable user turn without appending its existing memory twice', async () => {
    const { plugin, events } = fixture();
    const injected = hook('<memos-project-memory-context>\nexisting retrieval\n</memos-project-memory-context>');
    const result = await plugin.hooks.beforeRun({ snapshot: { agentId: 'a', runId: 'resumed', messages: [user(), injected] } });
    const start = events.find(event => event.event === 'turn-start')!;
    assert.equal(start.turnKey, 'u1');
    assert.equal(start.userInput, '  original input\nline 2  ');
    assert.match(result.appendContext!,/MemOS usage guidance/);
    assert.doesNotMatch(result.appendContext!,/existing retrieval|PERSONAL|PROJECT|memos-project-memory-context/);
    assert.equal(start.records?.[0]?.message?.chat_time ?? '', '2026-12-10T06:00:00.123Z');
  });

  test('Cline captures native tool messages once rather than synthesizing a second untimed result', async () => {
    const {plugin,events}=fixture(),snapshot={agentId:'a',runId:'run',messages:[user()]};
    await plugin.hooks.beforeRun({snapshot});
    const before=events.length;
    await plugin.hooks.afterTool({snapshot,toolCall:{toolCallId:'call',toolName:'echo',input:{}},result:{output:'RESULT'}});
    await plugin.hooks.onEvent({snapshot,type:'tool-finished',message:{id:'native-tool',role:'tool',createdAt:1796882402100,
      content:[{type:'tool-result',toolCallId:'call',toolName:'echo',output:'RESULT'}]}});
    const records=events.slice(before).flatMap(event=>event.records??[]);
    assert.equal(records.length,1);
    assert.equal(records[0]!.sourceId,'message:native-tool');
  });

  for(const cold of [true,false])test(`Cline continuation ${cold?'restores a missing server cache':'does not requery a genuine EMPTY result'}`,async()=>{
    const events:AgentEvent[]=[];
    const send=Object.assign(async(event:AgentEvent):Promise<EventResult>=>{
      events.push(event);
      return {sessionId:'local',conversationId:event.turnKey??null,overview:'',context:'',
        retrieval:{status:'EMPTY',content:''},...(cold&&event.event==='trace-available'?{retrievalMissing:true}:{})} as EventResult;
    },{activation:async()=>true});
    const plugin=createPlugin(send);plugin.setup({},{session:{sessionId:'native'},cwd:'/fixture'});
    const snapshot={agentId:'a',runId:'first',messages:[user()]};
    const initial=await plugin.hooks.beforeRun({snapshot});
    const result=await plugin.hooks.beforeRun({snapshot:{...snapshot,runId:'continued',messages:[user(),hook(initial.appendContext!)]}});
    const starts=events.filter(event=>event.event==='turn-start');
    assert.equal(starts.length,cold?2:1);
    assert.ok(starts.every(event=>event.turnKey==='u1'&&event.userInput==='  original input\nline 2  '));
    assert.equal(result.appendContext,undefined);
  });

  for(const cold of [true,false])test(`Cline restores the retrieval body after compaction with a ${cold?'cold':'warm'} server cache`,async()=>{
    const events:AgentEvent[]=[];
    const send=Object.assign(async(event:AgentEvent):Promise<EventResult>=>{
      events.push(event);
      const missing=cold&&event.event==='trace-available';
      return {sessionId:'local',conversationId:event.turnKey??null,overview:'',context:'',
        retrieval:{status:missing?'EMPTY':'FOUND',content:missing?'':'PERSONAL_AND_PROJECT_RESULT'},
        ...(missing?{retrievalMissing:true}:{})};
    },{activation:async()=>true});
    const plugin=createPlugin(send);plugin.setup({},{session:{sessionId:'native'},cwd:'/fixture'});
    const snapshot={agentId:'a',runId:'first',messages:[user()]};
    assert.match((await plugin.hooks.beforeRun({snapshot})).appendContext!,/PERSONAL_AND_PROJECT_RESULT/);
    const restored=await plugin.hooks.beforeRun({snapshot:{...snapshot,runId:'resumed'}});
    assert.match(restored.appendContext!,/PERSONAL_AND_PROJECT_RESULT/);
    assert.equal(events.filter(event=>event.event==='turn-start').length,cold?2:1);
  });
}
