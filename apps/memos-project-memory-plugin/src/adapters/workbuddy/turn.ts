import type { Message, TraceInput } from '../types.ts';
import { isInternalTranscriptRecord, normalizeTaskTrace } from '../_shared/task-trace.ts';
import { object, textField } from '../_shared/transcript.ts';
import { historyTime, workBuddySource } from './normalize.ts';

type Outcome = 'failed' | 'cancelled' | 'interrupted';
type Request = {
    records: Map<string,TraceInput>;
    terminal?: Record<string,unknown>;
    invalid?: boolean;
};

/** One reader for live hooks, restart recovery and explicit history. Only native IDs own rows. */
export class WorkBuddyTranscript {
    private requests = new Map<string,Request>();
    private owners = new Map<string,string>();
    private current?: Request;
    private sessionId: string;
    constructor(sessionId:string) { this.sessionId=sessionId; }

    add(input: TraceInput) {
        const raw = object(input.raw), data = object(raw.providerData);
        if (isInternalTranscriptRecord('workbuddy',raw)) return;
        if (raw.type === 'unparsed' && this.current) this.current.invalid = true;
        if (raw.type === 'acp-terminal-state') {
            const request = typeof raw.requestId==='string' && this.requests.get(raw.requestId);
            if (!request || raw.sessionId && raw.sessionId !== this.sessionId) return;
            request.terminal = raw;
            return;
        }
        if (!['message','function_call','function_call_result'].includes(String(raw.type))) return;
        const key = textField(data,'conversationRequestId');
        if (raw.type === 'message' && raw.role === 'user') {
            if (data.startsNewUserRequest !== true || !key || raw.sessionId !== this.sessionId) {
                this.current = undefined;
                return;
            }
            this.current = this.requests.get(key) ?? {records:new Map()};
            this.requests.set(key,this.current);
        }
        const request = key && this.requests.get(key);
        const sourceId = workBuddySource(raw);
        if (!request || !sourceId || raw.sessionId !== this.sessionId) {
            const affected = request || this.current;
            if (affected) affected.invalid = true;
            return;
        }
        const owner = this.owners.get(sourceId);
        if (owner && owner !== key) {
            request.invalid = true;
            this.requests.get(owner)!.invalid = true;
            return;
        }
        this.owners.set(sourceId,key);
        const record = normalizeTaskTrace('workbuddy',{...input,nativeTurnId:key,sourceId});
        if (!record?.message) return;
        const prior = request.records.get(sourceId);
        // Append-only snapshots may contain both a partial and a completed version.
        if (prior && object(prior.raw).status === 'completed' && raw.status !== 'completed') return;
        const time = historyTime(raw) ?? prior?.message?.chat_time;
        if (time) record.message.chat_time = time;
        else delete record.message.chat_time;
        delete object(record.raw).workBuddyEnd;
        request.records.set(sourceId,record);
    }

    *turns() {
        for (const [key,request] of this.requests) {
            const records = [...request.records.values()];
            const terminal = request.terminal, last = records.at(-1);
            const reason = terminal?.stopReason;
            const outcome: Outcome | undefined = reason === 'interrupted' ? 'interrupted'
                : ['cancelled','canceled','aborted'].includes(String(reason)) ? 'cancelled'
                : ['error','failed','refusal'].includes(String(reason)) ? 'failed' : undefined;
            const time = terminal && historyTime(terminal);
            // Keep only the timed prefix so late clock repairs preserve native order.
            const gap = records.findIndex(r=>!r.message?.chat_time);
            const valid = !request.invalid && gap<0 && records.filter(r=>r.message?.role==='user').length===1;
            let completedAt: string | undefined;
            if (last && time && valid) {
                const raw = object(last.raw);
                if (outcome) {
                    raw.workBuddyEnd = outcome;
                    completedAt = time;
                } else if (reason==='end_turn' && terminal.parentId===raw.id
                    && !records.some(r=>object(r.raw).status==='incomplete'
                        && !(r.message?.role==='tool' && r.message.isError===true))) {
                    raw.workBuddyEnd = 'final';
                    if (workBuddyGap(records.map(r=>r.message!),raw)) delete raw.workBuddyEnd;
                    else completedAt = time;
                }
            }
            yield {key,records:gap<0 ? records : records.slice(0,gap),outcome,completedAt,invalid:request.invalid};
        }
    }
}

export function workBuddyGap(messages: Message[], raw: Record<string,unknown>) {
    if (messages.some(m=>!m.chat_time)) return 'missing_chat_time';
    const last = messages.at(-1);
    if (last?.role !== 'assistant' || last.tool_calls?.length || raw.type !== 'message'
        || raw.status !== 'completed' || raw.workBuddyEnd !== 'final') return 'missing_assistant';
    const calls = new Set(messages.flatMap(m=>m.tool_calls?.map(call=>object(call).id) ?? []));
    for (const m of messages) if (m.role === 'tool' && !calls.delete(m.tool_call_id)) return 'missing_tool_call';
    return calls.size ? 'missing_tool_result' : null;
}
