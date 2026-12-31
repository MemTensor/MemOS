import { initializeReceiptClock } from '../../storage/auxiliary-retention.ts';
import { encoded, mcpText } from '../_shared/tool-result.ts';
import { encodeTraceRaw } from '../../storage/trace-content.ts';
import { open, readFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { homedir } from 'node:os';
import { join, resolve } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import type { AgentEvent, Message, TraceInput } from '../types.ts';
import { boundedMessageId, messageMetadata, sourceRow, messagePart, object, textField } from '../_shared/transcript.ts';
import type { Store } from '../../storage/store.ts';
import { normalizeTaskTrace } from '../_shared/task-trace.ts';
import { currentBudget, throwIfExpired } from '../_shared/deadline.ts';

function transcriptPath(event: AgentEvent, env: NodeJS.ProcessEnv): string {
  const path = textField(object(event.raw), 'transcriptPath');
  const home = env.HOME ?? homedir();
  if (path) return path.startsWith('~/') ? join(home, path.slice(2)) : path;
  return join(env.COPILOT_HOME || join(home, '.copilot'), 'session-state', event.nativeSessionId, 'events.jsonl');
}

const invocationPrefix = 'userPromptTransformed:invocation:';
function submissionKey(input: Record<string, any>, invocation: string): string {
  return textField(input, 'prompt_id', 'promptId', 'generation_id', 'turn_id', 'turnId') ?? invocationPrefix + invocation;
}
function nativeRows(transcript: string): NativeRow[] {
  const rows = new Map<string, NativeRow>();
  // A live JSONL append may leave a partial tail. Only committed lines can
  // establish identity; unrelated future bytes must not invalidate an old receipt.
  for (const line of transcript.slice(0, transcript.lastIndexOf('\n') + 1).split('\n')) {
    if (!line.trim()) continue;
    const row = sourceRow(object(JSON.parse(line)));
    if (typeof row.id !== 'string' || !row.id) throw new Error('Copilot 原生事件缺少稳定 ID');
    const prior = rows.get(row.id);
    if (prior && JSON.stringify(prior) !== JSON.stringify(row)) throw new Error('Copilot 原生事件 ID 内容冲突');
    rows.set(row.id, row);
  }
  return [...rows.values()];
}
// Prompt identity only needs the event links and a few host fields. Do not
// replay task bodies or re-read the entire file when hook.start is appended late.
class InvocationIndex {
  private offset = 0;
  private fileId?: string;
  private rows = new Map<string, NativeRow>();
  private signatures = new Map<string, string>();

  async refresh(path: string) {
    const file = await open(path, 'r');
    try {
      const stat = await file.stat();
      const id = stat.dev+':'+stat.ino;
      if (!stat.isFile() || this.fileId && (this.fileId !== id || stat.size < this.offset))
        throw new Error('Copilot native event source changed during identity verification');
      this.fileId = id;
      const bytes = Buffer.alloc(stat.size - this.offset);
      let at = 0;
      while (at < bytes.length) {
        const { bytesRead } = await file.read(bytes, at, bytes.length-at, this.offset+at);
        if (!bytesRead) throw new Error('Copilot native event source truncated');
        at += bytesRead;
      }
      const end = bytes.lastIndexOf(10)+1;
      for (const line of bytes.subarray(0,end).toString('utf8').split('\n')) {
        if (!line.trim()) continue;
        const row = sourceRow(object(JSON.parse(line)));
        if (typeof row.id !== 'string' || !row.id) throw new Error('Copilot 原生事件缺少稳定 ID');
        const hash = createHash('sha256').update(JSON.stringify(row)).digest('hex');
        if (this.signatures.has(row.id) && this.signatures.get(row.id)!==hash)
          throw new Error('Copilot 原生事件 ID 内容冲突');
        this.signatures.set(row.id,hash);
        const data = object(row.data), input = object(data.input);
        const metadata = row.type === 'session.start' ? { sessionId:data.sessionId, context:{cwd:object(data.context).cwd} }
          : {hookType:data.hookType,hookInvocationId:data.hookInvocationId,
             input:{sessionId:input.sessionId,timestamp:input.timestamp,cwd:input.cwd}};
        this.rows.set(row.id,{id:row.id,parentId:row.parentId,agentId:row.agentId,type:row.type,data:metadata});
      }
      this.offset += end;
      return [...this.rows.values()];
    } finally { await file.close(); }
  }
}

/** The CLI emits hook.start before invoking the command, but its disk append
 * can lag the callback. Wait for exact native evidence, never a newer turn. */
async function hookInvocation(event: AgentEvent, name: string, env: NodeJS.ProcessEnv, pendingOnly: boolean): Promise<string> {
  const input = object(event.raw), deadlineAt = currentBudget().deadlineAt;
  const index = new InvocationIndex();
  for (let attempt = 0; attempt < 30; attempt++) {
    throwIfExpired(deadlineAt);
    let rows: NativeRow[] = [];
    try { rows = await index.refresh(transcriptPath(event, env)); }
    catch (error) { if (object(error).code !== 'ENOENT') throw error; }
    throwIfExpired(deadlineAt);
    const closed = new Set(rows.filter(row => !row.agentId && row.type === 'hook.end' && object(row.data).hookType === name)
      .map(row => object(row.data).hookInvocationId));
    const candidates = rows.filter(row => {
      const data = object(row.data), source = object(data.input);
      return !row.agentId && row.type === 'hook.start' && data.hookType === name
        && source.sessionId === event.nativeSessionId && source.timestamp === input.timestamp
        && resolve(String(source.cwd ?? '')) === resolve(event.cwd)
        && (!pendingOnly || !closed.has(data.hookInvocationId));
    });
    if (!candidates.length) { if (attempt < 29) await delay(60); continue; }
    const invocation = object(candidates[0]?.data).hookInvocationId;
    // Once ambiguity is visible, waiting for one candidate to finish would
    // turn this into an unsafe latest/open-turn guess.
    if (candidates.length !== 1 || typeof invocation !== 'string' || !invocation.trim())
      throw new Error('Copilot Hook 无法对应唯一的原生调用');
    const byId = new Map(rows.map(row => [String(row.id), row])), visited = new Set<string>();
    let current: NativeRow | undefined = candidates[0];
    while (current?.parentId !== null) {
      const parent = current?.parentId;
      if (typeof parent !== 'string' || visited.has(parent)) throw new Error('Copilot 原生事件链缺失或循环');
      visited.add(parent); current = byId.get(parent);
      if (!current) throw new Error('Copilot 原生事件链缺少对应父事件');
    }
    const header = object(current?.data);
    if (current?.type !== 'session.start' || header.sessionId !== event.nativeSessionId
      || resolve(String(object(header.context).cwd ?? '')) !== resolve(event.cwd)) throw new Error('Copilot 原生会话身份或项目目录不匹配');
    return invocation;
  }
  throw new Error('Copilot 原生 Hook 来源尚未落盘，当前调用不可用');
}

export async function copilotNotification(event: AgentEvent, name: string, env: NodeJS.ProcessEnv): Promise<AgentEvent> {
  const input = object(event.raw);
  if (typeof input.timestamp !== 'number' || !Number.isFinite(input.timestamp)) throw new Error('Copilot 结束通知缺少可靠时间标识');
  const hookInvocationId = await hookInvocation(event, name, env, false);
  return { ...event, event: 'trace-available', records: [], raw: { hook_event_name: name, timestamp: input.timestamp, createdAt: input.createdAt,
    hookInvocationId, transcriptPath: transcriptPath(event, env) } };
}

/** Persist only completion notifications; reuse the service's existing sync cycle. */
export class CopilotCapture {
  private running: Promise<void> | undefined;
  private closed = false;
  private store: Store;
  constructor(store: Store) {
    this.store = store;
    store.db.exec('CREATE TABLE IF NOT EXISTS copilot_receipts(id TEXT PRIMARY KEY,event TEXT NOT NULL,scopeId TEXT NOT NULL,enabledAt TEXT NOT NULL,error TEXT)');
    initializeReceiptClock(store.db, 'copilot_receipts');
  }
  close() { this.closed = true; }
  enqueue(event: AgentEvent) {
    const session = this.store.sessionForEvent(event);
    const scope = session && session.cwd === event.cwd ? this.store.memory.localSession(session) : this.store.memory.local('copilot-cli',event.cwd);
    if (!scope?.enabledAt || !this.store.memory.accepts(scope.id, this.store.memory.recordTime(event.raw))) return;
    const raw = object(event.raw), id = JSON.stringify([event.nativeSessionId, raw.hook_event_name, raw.hookInvocationId ?? raw.timestamp]);
    this.store.db.prepare('INSERT OR IGNORE INTO copilot_receipts(id,event,scopeId,enabledAt,receivedAt) VALUES(?,?,?,?,?)').run(id, JSON.stringify(event), scope.id, scope.enabledAt, new Date().toISOString());
    return true;
  }
  async flush(): Promise<void> {
    if (this.running) return this.running;
    this.running = this.collect().finally(() => { this.running = undefined; });
    return this.running;
  }
  private async collect() {
    for (const receipt of this.store.rows('SELECT * FROM copilot_receipts ORDER BY rowid')) {
      if (this.closed) return;
      const scope = this.store.memory.get(String(receipt.scopeId));
      if (!this.store.memory.configured('copilot-cli')) return;
      if (!scope || receipt.enabledAt !== this.store.memory.captureStart('copilot-cli')) {
        this.store.db.prepare('DELETE FROM copilot_receipts WHERE id=?').run(String(receipt.id)); continue;
      }
      try {
        const notification = JSON.parse(String(receipt.event)) as AgentEvent;
        const received = Date.parse(String(object(notification.raw).createdAt));
        if (Number.isFinite(received) && received < Date.now()-7*86400000) {
          this.store.db.prepare('DELETE FROM copilot_receipts WHERE id=?').run(String(receipt.id));
          this.store.diagnostic('Copilot 轨迹补读已过期');
          continue;
        }
        let event = await copilotEvent(notification, String(object(notification.raw).hook_event_name), process.env);
        if (this.closed) return;
        if (!this.store.memory.configured('copilot-cli')) continue;
        const session = this.store.sessionForEvent(event);
        let turn = session && event.turnKey && this.store.row('SELECT * FROM turns WHERE sessionId=? AND nativeKey=turn_key(?)', String(session.id), event.turnKey);
        if (session && !turn) {
          // Old installations reserved timestamp keys before the native user ID
          // was known. Reuse only an unambiguous native invocation, or a trace
          // already carrying this exact native message ID; never merge collisions.
          const source = nativeRows(await readFile(transcriptPath(notification, process.env), 'utf8'));
          const submission = source.find(row => !row.agentId && row.type === 'hook.start' && object(row.data).hookType === 'userPromptTransformed'
            && submissionKey(object(object(row.data).input), String(object(row.data).hookInvocationId)) === event.turnKey);
          const timestamp = object(object(submission?.data).input).timestamp;
          const legacyKey = `userPromptTransformed:${timestamp}`, legacySource = `hook:${event.nativeSessionId}:${legacyKey}`;
          const legacy = typeof timestamp === 'number' && this.store.row('SELECT * FROM turns WHERE sessionId=? AND nativeKey=turn_key(?)', String(session.id), legacyKey);
          const stored = legacy && this.store.row('SELECT message FROM traces WHERE sessionId=? AND conversationId=? AND sourceId=source_key(?)', String(session.id), String(legacy.id), legacySource);
          const knownId = stored && object(JSON.parse(String(stored.message))).id;
          const currentId = event.records?.find(record => record.message?.role === 'user')?.message?.id;
          const sameClock = new Set(source.filter(row => !row.agentId && row.type === 'hook.start' && object(row.data).hookType === 'userPromptTransformed'
            && object(object(row.data).input).timestamp === timestamp).map(row => object(row.data).hookInvocationId));
          if (legacy && stored && (knownId ? knownId === currentId : sameClock.size === 1)) {
            turn = legacy;
            event = { ...event, turnKey: legacyKey, records: event.records?.map(record => ({ ...record, nativeTurnId: legacyKey,
              ...(record.message?.role === 'user' ? { sourceId: legacySource } : {}) })) };
          }
        }
        if (!session || !turn) throw new Error('Copilot 完成记录缺少对应的已登记用户轮');
        if (this.store.session(session.id,String(turn.id))?.objectId !== scope.id)
          throw new Error('Copilot 完成记录与已登记用户轮的项目不一致');
        event.records = this.store.admittedTraces('copilot-cli',scope.id,event.records ?? []);
        this.store.db.exec('BEGIN');
        try {
          if (!turn.completedAt || this.store.row("SELECT 1 FROM local_turn_state WHERE conversationId=? AND captureStatus='incomplete'",String(turn.id))) {
            // The submit Hook precedes the native user.message ID. Upgrade only
            // its verified, same-turn, never-sent record after native attribution.
            for (const record of event.records ?? []) {
              if (record.message?.role !== 'user' || !record.message.id) continue;
              const stored = this.store.row('SELECT * FROM traces WHERE sessionId=? AND sourceId=source_key(?) AND conversationId=?', String(session.id), record.sourceId, String(turn.id));
              if (!stored || this.store.row(`SELECT 1 FROM batches b WHERE (b.id=? OR EXISTS(SELECT 1 FROM batch_traces bt WHERE bt.batchId=b.id AND bt.traceId=?)) AND (b.attempts>0 OR b.uploaded=1) LIMIT 1`, stored.batchId as string ?? null, Number(stored.id))) continue;
              const previous = JSON.parse(String(stored.message)) as Message;
              const message = normalizeTaskTrace('copilot-cli', record)?.message;
              if (!message || previous.role !== message.role) continue;
              if (previous.id && previous.id !== message.id) throw new Error('Copilot 原生用户消息 ID 与已保存来源冲突');
              this.store.db.prepare('UPDATE traces SET message=?,raw=? WHERE id=?')
                .run(JSON.stringify(message), encodeTraceRaw({ ...object(JSON.parse(String(stored.raw))), message }, message), Number(stored.id));
            }
            this.store.capture(String(session.id), event.records ?? []);
            this.store.finalizeTurn(String(session.id), event.turnKey, this.store.memory.recordTime(notification.raw));
          }
          this.store.db.prepare('DELETE FROM copilot_receipts WHERE id=?').run(String(receipt.id));
          this.store.db.exec('COMMIT');
        } catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
      } catch (error) {
        if (this.closed) return;
        const message = error instanceof Error ? error.message : String(error);
        if (receipt.error !== message) this.store.diagnostic(`Copilot 轨迹补读: ${message}`);
        this.store.db.prepare('UPDATE copilot_receipts SET error=? WHERE id=?').run(message, String(receipt.id));
      }
    }
  }
}

function injectedUser(row: Record<string, unknown>): boolean {
  const data = object(row.data);
  return row.type === 'user.message' && (typeof data.source === 'string' && data.source.startsWith('skill-') || data.isAutopilotContinuation === true);
}

type NativeRow = Record<string, unknown>;
type Submission = { id: string; input: NativeRow; output?: NativeRow };
interface CopilotTurn {
  key: string;
  records: TraceInput[];
  openSteps: Set<string>;
  toolCalls: Map<string, 'pending' | 'complete'>;
  hasAnswer: boolean;
}

// Copilot 1.0.114 can keep an earlier originatingMessageId across submissions.
// Only the verified parent chain may supply that older ID. The interaction must
// identify the current user uniquely and never selects a different submission.
function assistantMatcher(user: NativeRow, ancestors: NativeRow[]) {
  const { messageId, interactionId } = object(user.data);
  const prior = ancestors.filter(row => row.type === 'user.message' && !row.agentId && !injectedUser(row))
    .map(row => object(row.data));
  const uniqueInteraction = typeof interactionId === 'string' && !!interactionId.trim()
    && !prior.some(data => data.interactionId === interactionId);
  const priorIds = new Set(prior.filter(data => typeof data.interactionId === 'string' && data.interactionId.trim())
    .map(data => data.messageId));
  return (assistant: NativeRow) => {
    const data = object(assistant.data), origin = data.originatingMessageId;
    if (typeof messageId !== 'string' || !messageId.trim() || typeof origin !== 'string' || !origin.trim()) return false;
    if (origin === messageId)
      return interactionId === undefined || data.interactionId === undefined || interactionId === data.interactionId;
    return uniqueInteraction && data.interactionId === interactionId && priorIds.has(origin);
  };
}

function submissionRows(event: AgentEvent, name: string, timestamp: number, transcript: string): NativeRow[] {
  const source: NativeRow[] = [];
  let boundary = false, invocation: unknown, acknowledged = false, parent: unknown;
  const all = nativeRows(transcript), expected = object(event.raw).hookInvocationId;
  const matches = all.filter(row => !row.agentId && row.type === 'hook.start' && object(row.data).hookType === name
    && object(object(row.data).input).timestamp === timestamp && object(object(row.data).input).sessionId === event.nativeSessionId
    && (expected === undefined || object(row.data).hookInvocationId === expected));
  if (matches.length !== 1) throw new Error('Copilot 结束通知无法对应唯一的原生调用');
  const target = object(matches[0]!.data).hookInvocationId;
  // Stop at this exact callback: a delayed/repeated Hook must not consume a newer turn.
  for (const row of all) {
    const data = object(row.data);
    if (!row.agentId && row.type === 'hook.start' && data.hookType === name && data.hookInvocationId === target) {
      if (typeof data.hookInvocationId !== 'string' || !data.hookInvocationId) throw new Error('Copilot 结束 Hook 缺少调用标识');
      boundary = true; invocation = data.hookInvocationId; parent = row.parentId; continue;
    }
    if (boundary) {
      if (!row.agentId && row.type === 'hook.end' && data.hookType === name && data.hookInvocationId === invocation) {
        if (data.success !== true || object(data.output).decision === 'block') throw new Error('Copilot 结束 Hook 未确认完成');
        acknowledged = true; break;
      }
      continue;
    }
    source.push(row);
  }
  if (!boundary) throw new Error('Copilot 原生记录尚未包含对应结束通知');
  if (!acknowledged) throw new Error('Copilot 等待结束 Hook 完成记录落盘');
  // Copilot's native parentId chain establishes the notification's exact
  // lineage. File order, prompt equality and the session's latest turn cannot.
  const events = new Map<string, NativeRow>();
  for (const row of source) {
    if (typeof row.id !== 'string') throw new Error('Copilot 原生事件缺少稳定 ID');
    const prior = events.get(row.id);
    if (prior && JSON.stringify(prior) !== JSON.stringify(row)) throw new Error('Copilot 原生事件 ID 内容冲突');
    events.set(row.id, row);
  }
  const rows: NativeRow[] = [], visited = new Set<string>();
  while (parent !== null) {
    if (typeof parent !== 'string' || visited.has(parent)) throw new Error('Copilot 原生事件链缺失或循环');
    const row = events.get(parent);
    if (!row) throw new Error('Copilot 原生事件链缺少对应父事件');
    visited.add(parent); rows.push(row); parent = row.parentId;
  }
  rows.reverse();
  const start = rows.find(row => row.type === 'session.start');
  if (!start || object(start.data).sessionId !== event.nativeSessionId || resolve(String(object(object(start.data).context).cwd ?? '')) !== resolve(event.cwd))
    throw new Error('Copilot 原生会话身份或项目目录不匹配');

  // Earlier conversations may predate installation. Only this submission's
  // source interval can establish the current local round.
  const userIndex = rows.findLastIndex(row => !row.agentId && row.type === 'user.message' && !injectedUser(row));
  if (userIndex < 0) return [];
  const priorUser = rows.findLastIndex((row, index) => index < userIndex && !row.agentId && row.type === 'user.message' && !injectedUser(row));
  const beginIndex = rows.findIndex((row, index) => index > priorUser && index < userIndex && !row.agentId
    && row.type === 'hook.start' && object(row.data).hookType === 'userPromptTransformed');
  if (beginIndex < 0) throw new Error('Copilot 用户消息缺少对应提交记录');
  const belongsToSubmission = assistantMatcher(rows[userIndex], rows.slice(0, userIndex));
  for (const row of rows.slice(userIndex + 1)) {
    if (!row.agentId && row.type === 'assistant.message' && !belongsToSubmission(row))
      throw new Error('Copilot 回答的用户消息归属不匹配');
  }
  return rows.slice(beginIndex);
}

function beginTurn(event: AgentEvent, row: NativeRow, submission?: Submission): CopilotTurn {
  const data = object(row.data);
  if (!submission?.output || submission.input.sessionId !== event.nativeSessionId || typeof submission.input.timestamp !== 'number'
    || !Number.isFinite(submission.input.timestamp) || resolve(String(submission.input.cwd ?? '')) !== resolve(event.cwd)
    || typeof data.messageId !== 'string' || !data.messageId || typeof data.content !== 'string')
    throw new Error('Copilot 用户消息无法与提交 Hook 可靠对应');
  const key = submissionKey(submission.input, submission.id);
  return {
    key,
    records: [{
      sourceId: `hook:${event.nativeSessionId}:${key}`, nativeTurnId: key,
      raw: row, message: messageMetadata({ role: 'user', id: data.messageId, content: String(data.content) }, row),
    }],
    openSteps: new Set(), toolCalls: new Map(), hasAnswer: false,
  };
}

function applyTurnEvent(turn: CopilotTurn, sessionId: string, row: NativeRow) {
  const data = object(row.data);
  const addRecord = (message: Message) => {
    message = messageMetadata(message, row);
    if (row.type === 'assistant.message') message = messagePart(message, 'body');
    turn.records.push({ sourceId: `copilot:${sessionId}:${row.id}`, nativeTurnId: turn.key, raw: row, message });
  };
  if (row.type === 'assistant.turn_start') { turn.openSteps.add(String(data.turnId)); return; }
  if (row.type === 'assistant.turn_end') {
    if (!turn.openSteps.delete(String(data.turnId))) throw new Error('Copilot 模型步骤结束缺少对应开始记录');
    return;
  }
  if (row.type === 'assistant.message') {
    if (typeof data.content !== 'string') throw new Error('Copilot 回答正文格式无法识别');
    const calls = Array.isArray(data.toolRequests) ? data.toolRequests.map(value => {
      const call = object(value);
      if (typeof call.toolCallId !== 'string' || typeof call.name !== 'string') throw new Error('Copilot 工具调用格式无法识别');
      return { id: call.toolCallId, type: 'function', function: { name: call.name, arguments: typeof call.arguments === 'string' ? call.arguments : JSON.stringify(call.arguments) } };
    }) : [];
    for (const call of calls) turn.toolCalls.set(call.id, 'pending');
    if (data.content.trim() || calls.length) addRecord({ role: 'assistant', content: data.content, ...(calls.length ? { tool_calls: calls } : {}) });
    if (data.content.trim() && !calls.length) turn.hasAnswer = true;
  } else if (row.type === 'tool.execution_start') {
    if (typeof data.toolCallId !== 'string' || typeof data.toolName !== 'string') throw new Error('Copilot 工具开始记录缺少身份');
    if (!turn.toolCalls.has(data.toolCallId)) {
      turn.toolCalls.set(data.toolCallId, 'pending');
      addRecord({ role: 'assistant', content: '', tool_calls: [{ id: data.toolCallId, type: 'function', function: { name: data.toolName, arguments: typeof data.arguments === 'string' ? data.arguments : JSON.stringify(data.arguments) } }] });
    }
  } else if (row.type === 'tool.execution_complete') {
    if (typeof data.toolCallId !== 'string' || !turn.toolCalls.has(data.toolCallId)) throw new Error('Copilot 工具结果缺少对应调用');
    turn.toolCalls.set(data.toolCallId, 'complete');
    const body = data.result != null && data.error != null ? { result: data.result, error: data.error } : data.result ?? data.error ?? '';
    addRecord({ role: 'tool', tool_call_id: data.toolCallId, content: JSON.stringify(body), ...(data.success === false ? { isError: true } : {}) });
  }
}

function replaySubmission(event: AgentEvent, rows: NativeRow[]): AgentEvent {
  let pending: Submission | undefined;
  let current: CopilotTurn | undefined;
  const children = new Map<string, CopilotTurn & {parentToolCallId: string}>();
  const seen = new Map<string, string>();
  for (const row of rows) {
    const data = object(row.data);
    if (typeof row.id !== 'string') throw new Error('Copilot 原生事件缺少稳定 ID');
    const serialized = JSON.stringify(row), prior = seen.get(row.id);
    if (prior) { if (prior !== serialized) throw new Error('Copilot 原生事件 ID 内容冲突'); continue; }
    seen.set(row.id, serialized);
    if (injectedUser(row)) continue;
    if (row.agentId) {
      // Only an explicit spawn under this submission establishes ownership.
      // Child tool IDs and turn boundaries are independent of the main agent.
      if (!current || typeof row.agentId !== 'string') continue;
      const child = children.get(row.agentId);
      if (row.type === 'subagent.started') {
        if (child || data.parentId || typeof data.toolCallId !== 'string' || current.toolCalls.get(data.toolCallId) !== 'pending')
          children.delete(row.agentId);
        else children.set(row.agentId, { key: current.key, parentToolCallId: data.toolCallId, records: [], openSteps: new Set(), toolCalls: new Map(), hasAnswer: false });
      } else if (child) {
        try { applyTurnEvent(child, event.nativeSessionId, row); }
        catch { children.delete(row.agentId); } // Incomplete child evidence cannot invalidate a verified parent.
      }
      continue;
    }
    if (row.type === 'hook.start' && data.hookType === 'userPromptTransformed') {
      if (pending || typeof data.hookInvocationId !== 'string' || !data.hookInvocationId) throw new Error('Copilot 提交调用记录重叠或缺少标识');
      pending = { id: data.hookInvocationId, input: object(data.input) }; continue;
    }
    if (row.type === 'hook.end' && data.hookType === 'userPromptTransformed') {
      if (!pending || data.hookInvocationId !== pending.id || data.success !== true || object(data.output).decision === 'block')
        throw new Error('Copilot 提交 Hook 未确认完成');
      pending.output = object(data.output); continue;
    }
    if (row.type === 'user.message') {
      current = beginTurn(event, row, pending);
      children.clear();
      pending = undefined;
      continue;
    }
    if (current) applyTurnEvent(current, event.nativeSessionId, row);
  }
  if (!current) return { ...event, event: 'trace-available', records: [] };
  if (pending || current.openSteps.size || [...current.toolCalls.values()].includes('pending') || !current.hasAnswer)
    throw new Error('Copilot 轮次正文或执行完成证据不完整，暂不上传');
  if (children.size) {
    for (const [agentId, child] of children) {
      if (child.openSteps.size || [...child.toolCalls.values()].includes('pending')) continue;
      const scoped = (id: unknown) => boundedMessageId('child:' + encodeURIComponent(agentId) + ':' + encodeURIComponent(String(id)));
      for (const record of child.records) {
        const m = record.message!;
        m.role_id = agentId;
        m.parentToolCallId = child.parentToolCallId;
        if (m.tool_calls) m.tool_calls = m.tool_calls.map(call => ({...object(call), id: scoped(object(call).id)}));
        if (m.tool_call_id) m.tool_call_id = scoped(m.tool_call_id);
        current.records.push(record);
      }
    }
    const order = new Map(rows.map((row,i) => [row.id,i]));
    current.records.sort((a,b) => order.get(object(a.raw).id)! - order.get(object(b.raw).id)!);
  }
  // Never use session-end's generic "finish all turns" path for a single verified round.
  return { ...event, event: 'turn-end', nativeTurnId: undefined, turnKey: current.key, records: current.records };
}

/** Copilot events.jsonl is an event stream, not a role/content transcript. */
export async function copilotEvent(event: AgentEvent, name: string, env: NodeJS.ProcessEnv): Promise<AgentEvent> {
  const input = object(event.raw);
  const timestamp = input.timestamp;
  if (name === 'sessionStart') return { ...event, records: [] };
  if (name === 'userPromptTransformed') {
    if (typeof timestamp !== 'number' || !Number.isFinite(timestamp) || typeof input.prompt !== 'string')
      throw new Error('Copilot 提交缺少可靠时间标识或原始输入');
    const invocation = event.nativeTurnId ? '' : textField(input, 'hookInvocationId') ?? await hookInvocation(event, name, env, true);
    const turnKey = event.nativeTurnId ?? submissionKey(input, invocation);
    return { ...event, nativeTurnId: undefined, turnKey, records: [{
      sourceId: `hook:${event.nativeSessionId}:${turnKey}`,
      nativeTurnId: turnKey, raw: input, message: { role: 'user', content: input.prompt },
    }] };
  }
  // Tool callbacks are notifications. The native stream owns calls and results,
  // avoiding separate Hook copies without native call IDs.
  if (!['agentStop', 'sessionEnd'].includes(name)) return { ...event, event: 'trace-available', records: [] };
  if (typeof timestamp !== 'number' || !Number.isFinite(timestamp)) throw new Error('Copilot 结束通知缺少可靠时间标识');

  const transcript = await readFile(transcriptPath(event, env), 'utf8');
  const rows = submissionRows(event, name, timestamp, transcript);
  return replaySubmission(event, rows);
}

/** Resolve one MCP call through its exact native assistant/user/submission parent chain. */
export function copilotToolOwner(input:unknown[],nativeSessionId:string,toolCallId:string):{agentType:string;nativeSessionId:string;nativeTurnId:string}|undefined {
 const rows=nativeRows(input.map(row=>JSON.stringify(row)).join('\n')+'\n');
 const owners=rows.filter(row=>!row.agentId&&row.type==='assistant.message'&&Array.isArray(object(row.data).toolRequests)
  &&(object(row.data).toolRequests as unknown[]).some(call=>object(call).toolCallId===toolCallId));
 if(owners.length!==1)return;
 const owner=owners[0]!,byId=new Map(rows.map(row=>[row.id,row])),chain:NativeRow[]=[],seen=new Set();
 let current:NativeRow|undefined=owner;
 while(current){
  if(seen.has(current.id))return;seen.add(current.id);chain.push(current);
  if(current.parentId===null)break;
  if(typeof current.parentId!=='string')return;current=byId.get(current.parentId);
 }
 if(!current||current.type!=='session.start'||object(current.data).sessionId!==nativeSessionId)return;
 const user=chain.find(row=>row.type==='user.message'&&!injectedUser(row)&&!row.agentId);
 if(!user)return;
 const preceding=chain.slice(chain.indexOf(user)+1),boundary=preceding.findIndex(row=>row.type==='user.message'&&!injectedUser(row));
 if(!assistantMatcher(user,preceding)(owner))return;
 const scope=boundary<0?preceding:preceding.slice(0,boundary);
 const submissions=scope.filter(row=>!row.agentId&&object(row.data).hookType==='userPromptTransformed'&&(row.type==='hook.start'||row.type==='hook.end'));
 // The ancestry is newest first. A single completed submission must own this user.
 if(submissions.length!==2||submissions[0].type!=='hook.end'||submissions[1].type!=='hook.start')return;
 const [end,start]=submissions;
 const data=object(start?.data),submission=object(data.input);
 if(object(end.data).hookInvocationId!==data.hookInvocationId||object(end.data).success!==true||object(object(end.data).output).decision==='block'||submission.sessionId!==nativeSessionId
  ||typeof data.hookInvocationId!=='string'||!data.hookInvocationId)return;
 return {agentType:'copilot-cli',nativeSessionId,nativeTurnId:submissionKey(submission,data.hookInvocationId)};
}

export function copilotOutput(name:string,context:string,input:unknown) {
  if(name==='sessionStart')return {additionalContext:context};
  if(name==='userPromptTransformed')return {modifiedTransformedPrompt:`${textField(object(input),'transformedPrompt','prompt') ?? ''}\n\n${context}`};
  return '';
}

export function copilotToolResult(raw:Record<string,unknown>,body:string) {
  if(raw.type!=='tool.execution_complete')return;
  const value=encoded(body);
  if(typeof value==='string')return value;
  const result=object(value);
  return mcpText(typeof result.content==='string'?{...result,content:[{type:'text',text:result.content}]}:value);
}

export const copilotReceiptFields = ['hookInvocationId'];

export function copilotHook(event:AgentEvent,name:string,env:NodeJS.ProcessEnv) {
  return name==='agentStop'||name==='sessionEnd'?copilotNotification(event,name,env):copilotEvent(event,name,env);
}

export function copilotBoundary(name:string) {
  if(name==='userprompttransformed')return 'turn-start';
  if(name==='agentstop')return 'turn-end';
}
