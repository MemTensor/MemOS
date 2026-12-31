import type { TraceInput } from '../types.ts';
import { isInternalTranscriptRecord, normalizeTaskTrace } from '../_shared/task-trace.ts';
import { object, textField } from '../_shared/transcript.ts';
import { historyTime } from './history.ts';

export type KimiTurn = {
  key: string;
  records: TraceInput[];
  completedAt?: string;
  outcome?: 'failed' | 'interrupted' | 'cancelled';
  missingCompletionTime?: boolean;
};

function turnNumber(value: unknown) {
  const n = typeof value === 'string' && /^\d+$/.test(value) ? Number(value) : value;
  return typeof n === 'number' && Number.isSafeInteger(n) && n >= 0 ? n : undefined;
}

// Older Kimi hosts omit the turn number at submit. Only project the wire clock;
// tool arguments, messages and turn history belong to the independent reader.
export class KimiTurnClock {
  private next = 0;
  private cancelled = new Set<number>();
  get nextTurnId() { return String(this.next); }

  // Cancelled queued prompts can reserve a future ID.
  private advance(next: number) {
    this.next = next;
    while (this.cancelled.delete(this.next)) this.next++;
  }

  observe(raw: Record<string, unknown>) {
    const nested = raw.type === 'context.append_loop_event';
    const event = nested ? object(raw.event) : raw;
    const id = turnNumber(event.turnId);
    const key = String(id ?? this.next);
    if (raw.agentId === undefined || raw.agentId === 'main') {
      if (raw.type === 'turn.prompt') this.advance(Number(key) + 1);
      else if (id !== undefined && id >= this.next) {
        if (raw.type === 'turn.cancel' && raw.target !== undefined) {
          this.cancelled.add(id);
          this.advance(this.next);
        } else if (raw.type === 'turn.ended' || nested && event.type !== 'tool.result') this.advance(id + 1);
      }
    }
    return { event, nested, id, key };
  }
}

/** Shared wire reader for hooks, tool ownership, history and startup recovery. */
export class KimiTranscript {
  private readonly clock = new KimiTurnClock();
  private journal = new Map<string, KimiTurn>();
  private current?: KimiTurn;
  private promptId?: string;
  private calls = new Map<string, Record<string, unknown>>();
  private seenCalls = new Set<string>();
  private wire = false;

  get nextTurnId() { return this.clock.nextTurnId; }
  get activeKey() {
    return this.promptId && this.current?.records[0]?.message?.role === 'user' && !this.current.outcome
      ? this.current.key : undefined;
  }
  pendingCall(callId: string) {
    return this.activeKey ? this.calls.get(callId) : undefined;
  }
  *turns() {
    for (const turn of this.journal.values()) if (turn.records.length) yield turn;
  }

  private begin(key: string, promptId?: string) {
    this.calls.clear();
    this.seenCalls.clear();
    this.promptId = promptId;
    this.current = {key, records: []};
    this.journal.set(key, this.current);
  }

  add(input: TraceInput) {
    const raw = object(input.raw);
    if (raw.agentId !== undefined && raw.agentId !== 'main') return;
    const { event, nested, id, key } = this.clock.observe(raw);
    if (raw.type === 'turn.prompt') {
      this.wire = true;
      this.current = undefined;
      const promptId = textField(raw, 'promptId');
      if (id !== undefined && promptId && object(raw.origin).kind === 'user' && !this.journal.has(key))
        this.begin(key, promptId);
      return;
    }
    if (raw.type === 'turn.cancel' && raw.target !== undefined && id !== undefined) {
      if (this.current?.key === String(id)) this.current.outcome = 'cancelled';
      return;
    }
    if ((raw.type === 'turn.ended' || nested && event.type !== 'tool.result') && id !== undefined) {
      // A missing prompt boundary must never leave the previous tools authorized.
      if (this.current && id > Number(this.current.key)) this.current = undefined;
    }
    if (raw.type === 'turn.ended') {
      const turn = this.current;
      if (!turn || turn.key !== String(id)) return;
      turn.completedAt = historyTime(raw);
      if (!turn.completedAt) turn.missingCompletionTime = true;
      if (raw.reason === 'cancelled') turn.outcome = 'cancelled';
      else if (raw.reason === 'interrupted') turn.outcome = 'interrupted';
      else if (raw.reason !== 'completed' || this.calls.size) turn.outcome = 'failed';
      this.current = undefined;
      return;
    }
    if (this.wire && (!this.current || raw.type === 'unparsed' || raw.type === 'context.clear' || raw.type === 'context.undo')) {
      this.current = undefined;
      return;
    }
    if (isInternalTranscriptRecord('kimi-code',raw)) return;
    const record = normalizeTaskTrace('kimi-code', input);
    if (!this.wire) {
      // Older versions used flat messages and a separate completion marker.
      if (record?.message?.role === 'user') this.begin(record.nativeTurnId ?? textField(object(raw.data),'id') ?? textField(raw,'uuid','id') ?? record.sourceId);
      const turn = this.current;
      if (!turn) return;
      const stop = object(raw.message).stop_reason ?? object(raw.message).stopReason;
      if (stop === 'error' || raw.status === 'failed') turn.outcome = 'failed';
      if (stop === 'aborted' || raw.status === 'cancelled') turn.outcome = 'cancelled';
      if (raw.status === 'interrupted') turn.outcome = 'interrupted';
      if (record) turn.completedAt = undefined;
      if (['turn/end','turn.end','turn.completed','turn.finished'].includes(String(raw.type)) || ['end_turn','stop','error','aborted'].includes(String(stop)))
        turn.completedAt = historyTime(raw);
    }
    const turn = this.current;
    if (!turn || !record?.message) return;
    if (this.wire) {
      if (record.message.role === 'user') {
        const message = object(raw.message);
        if (turn.records.length || message.id !== this.promptId || object(message.origin).kind !== 'user') {
          this.current = undefined;
          return;
        }
      } else if (!turn.records.length || (event.type !== 'tool.result' && turn.key !== String(id))) return;
      const callId = textField(event, 'toolCallId');
      if (event.type === 'tool.call' && callId) {
        if (this.seenCalls.has(callId)) { this.current = undefined; return; }
        this.seenCalls.add(callId);
        this.calls.set(callId, event);
      }
      if (event.type === 'tool.result') {
        const call = callId && this.calls.get(callId);
        if (!call) return;
        if (event.parentUuid !== undefined && event.parentUuid !== call.uuid) { this.current = undefined; return; }
        this.calls.delete(callId);
      }
    }
    record.nativeTurnId = turn.key;
    const time = historyTime(raw);
    if (time) record.message.chat_time = time;
    else delete record.message.chat_time;
    turn.records.push(record);
  }
}
