import { captureEvent } from '../../_shared/transcript.ts';
import { randomUUID } from 'node:crypto';
import { setTimeout as delay } from 'node:timers/promises';
import type { CreateIdentity } from '../../_shared/create-context.ts';
import type { AgentEvent, TraceInput } from '../../types.ts';
import { userInputText } from '../../_shared/user-input.ts';
import { normalizeTaskTrace } from '../../_shared/task-trace.ts';
import { commandArgs } from '../../_shared/shell-command.ts';
import { DshToolCalls } from '../tool-calls.ts';
import { Bridge, message, sendEvent, type Data, type Send } from '../../opencode-v1/extension/bridge.ts';

import { retrievalNotice, withMemoryGuidance } from '../../_shared/memory-guidance.ts';
import { nativeMemos, memosToolDescription, memosToolSchema } from '../../_shared/native-memos-tool.ts';
import { serviceRequest, serviceRetryDelay } from '../../_shared/client.ts';
import type { CliResult, Request } from '../../../cli/run.ts';

export const name = 'memos-project-memory';
export const inject = ['sessions', 'systemPrompt', 'tools'];

interface Context {
  inject?(keys: string[], setup: (scope: {
    on: Context['on'];
    shellEnv: { register(contributor: {
      name: string; variables: Record<string, { description: string }>;
      resolve(exec: Data): NodeJS.ProcessEnv;
    }): void };
  }) => void): unknown;
  on(name: string, handler: (...args: any[]) => unknown): () => void;
  effect(setup: () => (() => unknown)): unknown;
  systemPrompt: {
    context(provider: {
      name: string; order: number; required: boolean; interpolate: boolean;
      text(context: ToolScope): string;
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
  pendingUser?: TraceInput;
  pending: Promise<void>;
  text: string;
  prepared: boolean;
  overview?: {message:Data;committed:boolean};
  toolCalls: DshToolCalls;
  toolStep?: { agent: Data; tools: object; turn: number; context: string; mcpContext: string };
}

type ToolScope = { agent?: Data; toolSet?: object; toolStep?: object };

// Desktop exposes toolStep, older hosts expose toolSet. Both must identify
// the same host-owned snapshot if supplied together.
function toolSnapshot({ toolStep, toolSet }: ToolScope) {
  if (toolStep !== undefined && toolSet !== undefined && toolStep !== toolSet) return;
  const snapshot = toolStep ?? toolSet;
  return snapshot && typeof snapshot === 'object' ? snapshot : undefined;
}

const unavailable = retrievalNotice('UNAVAILABLE');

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
  const createContext = send.createContext;
  const bridgeFor = (state: SessionState) => {
    if (!state.bridge) {
      state.bridge = new Bridge('deepseek-harness', state.session.header.cwd, Object.assign((event:AgentEvent) => {
        // Once admitted, the bridge owns delivery retries for this record.
        if (state.pendingUser && event.records?.some(row => row.sourceId === state.pendingUser?.sourceId)) state.pendingUser = undefined;
        // DSH owns naming and renames. Read its latest logged title, including
        // sessions that were already loaded when this extension attached.
        if (event.event !== 'turn-start' && !(event.event === 'trace-available' && !event.records)) return send(event);
        const latest = state.session.snapshotEvents?.().findLast((item: Data) => item.type === 'session/title');
        const title = latest?.data?.title;
        if (typeof title !== 'string' || !title.trim()) return send(event);
        return send({ ...event, title, ...(Number.isSafeInteger(latest.seq) && latest.seq >= 0 ? { titleRevision: latest.seq } : {}) });
      }, {
        stage: send.stage, activation: send.activation, delivered: send.delivered,
        createContext: createContext && (async (identity: CreateIdentity) => {
          try { return await createContext(identity); }
          catch (error) {
            const wait = serviceRetryDelay(error);
            if (identity.event !== 'turn-start' || wait === undefined) throw error;
            // A queued follow-up can inherit a failed probe from the preceding turn.
            await delay(wait);
            return createContext(identity);
          }
        }),
      }));
      if (state.turnKey) state.bridge.turns.set(state.session.id, state.turnKey);
    }
    return state.bridge;
  };
  const failed = (state: SessionState) => {
    // Capture failures must not discard the admitted step or call ownership.
    state.text = unavailable;
    state.prepared = false;
    warn();
  };
  const queue = (state: SessionState, operation: () => Promise<unknown>) => {
    state.pending = state.pending.then(operation).then(result => { if (result && typeof result === 'object' && 'sessionId' in result && (!result.sessionId || 'recallAllowed' in result && result.recallAllowed===false)) state.text = ''; }, () => { failed(state); });
  };
  const acknowledge = async (state:SessionState) => {
    if(!state.overview?.committed)return;
    try{await bridgeFor(state).delivered(state.session.id);}catch{warn();}
  };
  const removeContext = ctx.systemPrompt.context({
    name: 'memos-project-memory:retrieval', order: 220, required: true, interpolate: false,
    text(scope) {
      const { agent } = scope;
      if (!active || !agent) return '';
      // The host passes this same step-owned object to native and nested calls.
      const tools = toolSnapshot(scope);
      if (tools) proposedTools.set(agent, tools);
      else proposedTools.delete(agent);
      const state = agents.get(agent);
      return state && sessions.get(agent.session?.id) === state && (state.prepared || state.text) ? withMemoryGuidance(state.text) : '';
    },
  });
  const toolContext = (exec: Data, field: 'context' | 'mcpContext' = 'context'): string => {
    const state = sessions.get(exec.agent?.session?.id);
    const step = state?.toolStep;
    return active && step && step.agent === exec.agent && step.tools === toolSnapshot(exec) ? step[field] : '';
  };
  ctx.on('memos/mcp-context', (exec: Data) => toolContext(exec, 'mcpContext'));
  // Cordis scopes both registrations to the optional shell service's lifetime.
  ctx.inject?.(['shellEnv'], scope => {
    const calls = new Map<symbol, string>();
    scope.shellEnv.register({
      name, variables: { DSH_MEMOS_CALL_ID: { description: 'One-use MemOS command receipt.' } },
      resolve(exec) {
        const id = calls.get(exec.token);
        return id && toolContext(exec) ? { DSH_MEMOS_CALL_ID: id } : {};
      },
    });
    scope.on('tools/execute', async (exec: Data, next: () => Promise<unknown>) => {
      if (exec.name !== 'bash' || typeof exec.token !== 'symbol' || !toolContext(exec)) return next();
      const command = exec.arguments?.command;
      const args = typeof command === 'string' && commandArgs(command);
      const sessionId = exec.agent.session.id, turnId = sessions.get(sessionId)?.turnKey;
      if (!args || !turnId || args.includes('--help') || args.includes('-h')) return next();
      const call = { agentType: 'deepseek-harness', sessionId, callId: randomUUID() };
      const sendCall: Request = request ?? ((path, body) => serviceRequest(path, body, undefined, {},
        // A cancelled Bash call still needs to retire its unused receipt.
        path === '/api/shell-call/end' ? { deadlineAt: Date.now() + 1000 } : { signal: exec.signal }));
      const receipt = await sendCall<{registered: boolean}>('/api/shell-call', { ...call, turnId, args }).catch(() => undefined);
      if (!receipt?.registered) return next();
      calls.set(exec.token, call.callId);
      try { return await next(); }
      finally {
        calls.delete(exec.token);
        await sendCall('/api/shell-call/end', call).catch(() => {});
      }
    });
  });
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
      const bridge = bridgeFor(state);
      // Only the host event has the authoritative user timestamp. Keep at most
      // this turn's event until activation succeeds or explicitly denies capture.
      if (record?.message?.role === 'user' && state.turnKey && record.message.id === state.turnKey) state.pendingUser = record;
      if (!await bridge.active(session.id)) {
        state.pendingUser = undefined;
        if (!record) { await bridge.dispatch(session.id, 'turn-end'); state.text = ''; }
        return;
      }
      if (state.pendingUser) {
        const user = state.pendingUser;
        const result = await bridge.trace(session.id, user.raw, user.sourceId, user.message, state.turnKey);
        if (result.retrieval?.status !== 'UNAVAILABLE') state.pendingUser = undefined;
        if (record === user) return;
      }
      if (!record) { await bridge.dispatch(session.id, 'turn-end'); return; }
      const [unique] = state.toolCalls.filter([{ ...record, nativeSessionId: session.id, nativeTurnId: state.turnKey }]);
      if (unique) await bridge.trace(session.id, unique.raw, unique.sourceId, unique.message);
    });
  });
  ctx.on('agent/pre-step', async (payload: Data, next: () => Promise<Data>) => {
    if (!active) return next();
    const session = payload.agent.session, state = get(session);
    const previous = state.toolStep;
    const tools = proposedTools.get(payload.agent);
    proposedTools.delete(payload.agent);
    const step = tools && Number.isSafeInteger(payload.turn)
      ? { agent: payload.agent, tools, turn: payload.turn, context: '', mcpContext: '' } : undefined;
    state.toolStep = step;
    const isCurrent = () => active && payload.agent.session?.id === session.id && sessions.get(session.id) === state && state.toolStep === step;
    agents.set(payload.agent, state);
    await state.pending;
    if (!isCurrent()) return next();
    const input = payload.messages.findLast((item: Data) => item.source?.kind === 'user');
    // A continuation inherits the preceding admission, never a later bridge entry.
    const continuation = !input && previous?.agent === payload.agent && previous?.turn === payload.turn ? previous : undefined;
    const bridge = bridgeFor(state);
    const admitTools = () => {
      if (step && isCurrent()) {
        const creation = bridge.currentCreation(session.id, input?.id);
        step.context = creation?.createContext ?? continuation?.context ?? '';
        step.mcpContext = creation?.mcpContext ?? continuation?.mcpContext ?? '';
      }
      return next();
    };
    if (input?.id && state.turnKey !== input.id) {
      state.toolCalls.clear();
      state.pendingUser = undefined;
    }
    if (input && (state.turnKey !== input.id || !state.prepared)) {
      state.text = unavailable;
      try {
        if (!input.id) throw new Error('DeepSeek user message identity missing');
        state.turnKey = input.id;
        const result = await bridge.turn(session.id, input.id, [{ sourceId: `message:${input.id}`, raw: captureEvent(input), message: message(input) }],userInputText(input.content??''));
        if (!isCurrent()) return next();
        if (!result.sessionId && !result.conversationId && !result.context) {
          state.prepared = false;
          state.text = retrievalNotice(result.retrieval?.status);
          return admitTools();
        }
        if (typeof result.sessionId !== 'string' || !result.sessionId.trim()
          || typeof result.conversationId !== 'string' || !result.conversationId.trim()) {
          throw new Error('MemOS local session or user turn identity missing');
        }
        state.text = bridgeFor(state).context(session.id);
        state.prepared = true;
      } catch {
        failed(state);
        return admitTools();
      }
    } else if (state.prepared) {
      // Revalidate a reused result after configuration or Space binding changes;
      // observational refresh never initiates another cloud search.
      try {
        await bridgeFor(state).dispatch(session.id,'trace-available');
        if (isCurrent()) state.text = bridgeFor(state).context(session.id);
      } catch { failed(state); return admitTools(); }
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
