import { captureEvent, messageMetadata } from '../../_shared/transcript.ts';
import { randomUUID } from 'node:crypto';
import type { AgentEvent } from '../../types.ts';
import { userInputText } from '../../_shared/user-input.ts';
import { normalizeTaskTrace } from '../../_shared/task-trace.ts';
import { DshToolCalls } from '../tool-calls.ts';
import { Bridge, message, sendEvent, type Data, type Send } from '../../opencode-v1/extension/bridge.ts';

import { withMemoryGuidance } from '../../_shared/memory-guidance.ts';
import { nativeMemos, memosToolDescription, memosToolSchema } from '../../_shared/native-memos-tool.ts';
import { serviceRequest } from '../../_shared/client.ts';
import type { CliResult, Request } from '../../../cli/run.ts';

export const name = 'memos-project-memory';
export const inject = ['sessions', 'systemPrompt', 'tools'];

interface Context {
  on(name: string, handler: (...args: any[]) => unknown): () => void;
  effect(setup: () => (() => unknown)): unknown;
  systemPrompt: {
    context(provider: {
      name: string; order: number; required: boolean; interpolate: boolean;
      text(context: { agent?: Data; toolSet?: object }): string;
    }): () => void;
  };
  tools: {
    register(tool: {
      name: string; description: string; parameters: typeof memosToolSchema;
      output: { schema: { type: string }; render(args: unknown, value: CliResult): {type: 'text'; text: string}[] };
      execute(args: {args?: unknown} | null, execution: Data): Promise<CliResult>;
    }): () => void;
  };
  logger?: { warn(message: string): void };
}
interface SessionState {
  session: Data;
  bridge?: Bridge;
  turnKey?: string;
  pending: Promise<void>;
  text: string;
  prepared: boolean;
  overview?: {message:Data;committed:boolean};
  toolCalls: DshToolCalls;
  toolStep?: { agent: Data; toolSet: object; turn: number; context: string };
}

const unavailable = 'Memory retrieval is unavailable for this turn.';

/** Async identity preparation is refreshed by DSH before admitting its runtime snapshot. */
export function apply(ctx: Context, _config: unknown = {}, send: Send = sendEvent, request?: Request) {
  const sessions = new Map<string, SessionState>();
  const agents = new WeakMap<object, SessionState>();
  const proposedTools = new WeakMap<object, object>();
  let active = true;
  const warn = () => ctx.logger?.warn('MemOS local project memory operation failed; retry later.');
  const get = (session: Data): SessionState => {
    let state = sessions.get(session.id);
    if (!state) {
      if (!session.id || !session.header?.cwd) throw new Error('DeepSeek session identity or cwd missing');
      state = { session, pending: Promise.resolve(), text: '', prepared: false, toolCalls: new DshToolCalls() };
      sessions.set(session.id, state);
    }
    return state;
  };
  const bridgeFor = (state: SessionState) => {
    if (!state.bridge) {
      state.bridge = new Bridge('deepseek-harness', state.session.header.cwd, Object.assign((event:AgentEvent) => {
        // DSH owns naming and renames. Read its latest logged title, including
        // sessions that were already loaded when this extension attached.
        if (event.event !== 'turn-start' && !(event.event === 'trace-available' && !event.records)) return send(event);
        const latest = state.session.snapshotEvents?.().findLast((item: Data) => item.type === 'session/title');
        const title = latest?.data?.title;
        if (typeof title !== 'string' || !title.trim()) return send(event);
        return send({ ...event, title, ...(Number.isSafeInteger(latest.seq) && latest.seq >= 0 ? { titleRevision: latest.seq } : {}) });
      }, {activation:send.activation,createContext:send.createContext,delivered:send.delivered}));
      if (state.turnKey) state.bridge.turns.set(state.session.id, state.turnKey);
    }
    return state.bridge;
  };
  const failed = (state: SessionState) => {
    // Bridge serializes requests; discard its rejected tail so a later turn can recover.
    state.bridge = undefined;
    state.toolCalls.clear();
    state.text = unavailable;
    state.prepared = false;
    warn();
  };
  const clear = (state: SessionState) => { state.text = ''; state.prepared = false; state.overview = undefined; state.turnKey = undefined; state.toolCalls.clear(); };
  const queue = (state: SessionState, operation: () => Promise<unknown>) => {
    state.pending = state.pending.then(operation).then(result => { if (result && typeof result === 'object' && 'sessionId' in result && !result.sessionId) clear(state); }, () => { failed(state); });
  };
  const acknowledge = async (state:SessionState) => {
    if(!state.overview?.committed)return;
    try{await bridgeFor(state).delivered(state.session.id);}catch{warn();}
  };
  const removeContext = ctx.systemPrompt.context({
    name: 'memos-project-memory:retrieval', order: 220, required: true, interpolate: false,
    text({ agent, toolSet }) {
      if (!active || !agent) return '';
      // The host passes this same step-owned object to native and nested calls.
      if (toolSet) proposedTools.set(agent, toolSet);
      const state = agents.get(agent);
      return state && sessions.get(agent.session?.id) === state && (state.prepared || state.text) ? withMemoryGuidance(state.text) : '';
    },
  });
  const toolContext = (exec: Data): string => {
    const state = sessions.get(exec.agent?.session?.id);
    const step = state?.toolStep;
    return active && step && step.agent === exec.agent && step.toolSet === exec.toolSet ? step.context : '';
  };
  ctx.on('memos/mcp-context', toolContext);
  const removeTool = ctx.tools.register({
    name: 'memos', description: memosToolDescription, parameters: memosToolSchema,
    output: {
      schema: { type: 'object' },
      render: (_args, value) => [{type: 'text', text: JSON.stringify(value)}],
    },
    async execute(input, exec) {
      exec.signal?.throwIfAborted();
      if (!input || Object.keys(input).some(key => key !== 'args')) {
        return {ok: false, status: 'INVALID_INPUT', data: null, error: {message: 'Only business args are supported'}};
      }
      const context = toolContext(exec);
      return nativeMemos(input.args, context, request ?? ((path, body, headers) =>
        serviceRequest(path, body, undefined, headers, {signal: exec.signal})));
    },
  });
  ctx.effect(() => async () => {
    active = false;
    removeTool();
    removeContext();
    await Promise.all([...sessions.values()].map(state => state.pending));
    sessions.clear();
  });

  ctx.on('agent/created', async ({agent}:Data) => {
    if(!active)return;
    const state=get(agent.session);
    agents.set(agent,state);
    queue(state,async()=>{
      const result=await bridgeFor(state).start(agent.session.id);
      if(!active||sessions.get(agent.session.id)!==state)return;
      if(!result.overview||result.overviewDelivered)return;
      const message={id:randomUUID(),role:'user',source:{kind:name,form:'instructions'},content:[{type:'text',text:result.overview}]};
      state.overview={message,committed:false};
      agent.inject(message);
    });
    await state.pending;
  });
  ctx.on('session/event', (session: Data, event: Data) => {
    if (!active) return;
    const known = sessions.get(session.id);
    if (known && event.type === 'turn/end' && known.toolStep?.turn === event.data?.turn) known.toolStep = undefined;
    if(event.type==='user/message'&&known?.overview&&known.overview.message.id===event.data?.id&&event.data?.source?.kind===name){
      known.overview.committed=true;
      queue(known,()=>acknowledge(known));
    }
    if (event.type === 'session/title') {
      if (typeof event.data?.title !== 'string' || !event.data.title.trim()) return;
      const state = known ?? get(session);
      queue(state, () => bridgeFor(state).dispatch(session.id, 'trace-available'));
      return;
    }
    const record = normalizeTaskTrace('deepseek-harness', { sourceId: `event:${event.seq}`, raw: captureEvent(event) });
    if (!record && event.type !== 'turn/end') return;
    const state = known ?? get(session);
    queue(state, async () => {
      if (!await bridgeFor(state).active(session.id)) {
        if (!record) { await bridgeFor(state).dispatch(session.id, 'turn-end'); state.text = ''; }
        return;
      }
      if (!record) { await bridgeFor(state).dispatch(session.id, 'turn-end'); return; }
      const [unique] = state.toolCalls.filter([{ ...record, nativeSessionId: session.id, nativeTurnId: state.turnKey }]);
      if (unique) await bridgeFor(state).trace(session.id, unique.raw, unique.sourceId, unique.message);
    });
  });
  ctx.on('agent/pre-step', async (payload: Data, next: () => Promise<Data>) => {
    if (!active) return next();
    const session = payload.agent.session, state = get(session);
    const previous = state.toolStep;
    const toolSet = proposedTools.get(payload.agent);
    proposedTools.delete(payload.agent);
    const step = toolSet && Number.isSafeInteger(payload.turn)
      ? { agent: payload.agent, toolSet, turn: payload.turn, context: '' } : undefined;
    state.toolStep = step;
    const isCurrent = () => active && payload.agent.session?.id === session.id && sessions.get(session.id) === state && state.toolStep === step;
    agents.set(payload.agent, state);
    await state.pending;
    if (!isCurrent()) return next();
    const input = payload.messages.findLast((item: Data) => item.source?.kind === 'user');
    // A continuation inherits the preceding admission, never a later bridge entry.
    let token = !input && previous && previous.agent === payload.agent && previous.turn === payload.turn ? previous.context : '';
    const admitTools = () => {
      if (step && isCurrent()) step.context = token;
      return next();
    };
    if (input?.id && state.turnKey !== input.id) state.toolCalls.clear();
    try {
      if (input?.id) {
        const bridge = bridgeFor(state);
        await bridge.prepareCreation(session.id, 'turn-start', input.id, messageMetadata(message(input) ?? {role:'user',content:''},input).chat_time);
        if (!isCurrent()) return next();
        token = bridge.creationContexts.get(session.id)?.createContext ?? '';
      }
      if (!await bridgeFor(state).active(session.id)) {
        clear(state);
        if (input?.id) state.turnKey = input.id;
        return admitTools();
      }
    }
    catch { failed(state); return next(); }
    if (!isCurrent()) return next();
    if (input && (state.turnKey !== input.id || !state.prepared)) {
      state.text = unavailable;
      try {
        if (!input.id) throw new Error('DeepSeek user message identity missing');
        state.turnKey = input.id;
        const result = await bridgeFor(state).turn(session.id, input.id, [{ sourceId: `message:${input.id}`, raw: captureEvent(input), message: message(input) }],userInputText(input.content??''));
        if (!isCurrent()) return next();
        if (!result.sessionId && !result.conversationId && !result.context) { clear(state); return next(); }
        if (typeof result.sessionId !== 'string' || !result.sessionId.trim()
          || typeof result.conversationId !== 'string' || !result.conversationId.trim()) {
          throw new Error('MemOS local session or user turn identity missing');
        }
        state.text = bridgeFor(state).context(session.id);
        state.prepared = true;
      } catch {
        failed(state);
        return next();
      }
    } else if (state.prepared) {
      // Revalidate a reused result after configuration or Space binding changes;
      // observational refresh never initiates another cloud search.
      try {
        await bridgeFor(state).dispatch(session.id,'trace-available');
        if (isCurrent()) state.text = bridgeFor(state).context(session.id);
      } catch { failed(state); return next(); }
    }
    return admitTools();
  });
  ctx.on('session/flush', async (session: Data) => {
    const state = sessions.get(session.id);
    if (state) {await state.pending;await acknowledge(state);}
  });
  ctx.on('session/disposed', (session: Data) => {
    const state = sessions.get(session.id);
    if (!state) return;
    state.toolStep = undefined;
    state.text = '';
    queue(state, async () => {
      try { await bridgeFor(state).dispatch(session.id, 'session-end'); }
      finally { sessions.delete(session.id); }
    });
  });
}
