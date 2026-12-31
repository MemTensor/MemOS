import type { NativeTurn } from '../../storage/turn-capture.ts';
import { resolve } from 'node:path';
import type { Store } from '../../storage/store.ts';
import type { AgentEvent, Message, TraceInput } from '../types.ts';
import { normalizeTaskTrace } from '../_shared/task-trace.ts';
import { object, textField } from '../_shared/transcript.ts';
import { historyTime, internalWorkBuddyRecord, workBuddySource } from './normalize.ts';

type Outcome = 'failed' | 'cancelled' | 'interrupted';
type Request = {
    records: Map<string,TraceInput>;
    terminal?: Record<string,unknown>;
    invalid?: boolean;
};

// Both ACP and CLI use the same source identity and native message clock.
function taskRecord(input: TraceInput, key: string, sourceId: string, prior?: TraceInput) {
    const record = normalizeTaskTrace('workbuddy',{...input,nativeTurnId:key,sourceId});
    if (!record?.message) return;
    const time = historyTime(object(input.raw)) ?? prior?.message?.chat_time;
    if (time) record.message.chat_time = time;
    else delete record.message.chat_time;
    delete object(record.raw).workBuddyEnd;
    return record;
}

function markFinal(records: TraceInput[]) {
    const last = records.at(-1);
    if (!last || records.some(r=>object(r.raw).status==='incomplete'
        && !(r.message?.role==='tool' && r.message.isError===true))) return false;
    const raw = object(last.raw);
    raw.workBuddyEnd = 'final';
    if (!workBuddyGap(records.map(r=>r.message!),raw)) return true;
    delete raw.workBuddyEnd;
    return false;
}

/** One reader for live hooks, restart recovery and explicit history. Only native IDs own rows. */
export class WorkBuddyTranscript {
    private requests = new Map<string,Request>();
    private owners = new Map<string,string>();
    private current?: Request;
    private sessionId: string;
    constructor(sessionId:string) { this.sessionId=sessionId; }

    add(input: TraceInput) {
        const raw = object(input.raw), data = object(raw.providerData);
        if (internalWorkBuddyRecord(raw)) return;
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
        const prior = request.records.get(sourceId);
        // Append-only snapshots may contain both a partial and a completed version.
        if (prior && object(prior.raw).status === 'completed' && raw.status !== 'completed') return;
        const record = taskRecord(input,key,sourceId,prior);
        if (record) request.records.set(sourceId,record);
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
                } else if (reason==='end_turn' && terminal.parentId===raw.id && markFinal(records)) completedAt = time;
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

// A CLI FinalStop closes only the generation observed by UserPromptSubmit.
// A failed invocation can terminate before the transcript has been written.
export function acceptWorkBuddyHook(store: Store, sessionId: string | undefined, event: AgentEvent): boolean {
    if (event.event==='turn-start') return !!event.nativeTurnId;
    if (object(event.raw).hook_event_name !== 'FinalStop') return true;
    return event.event==='turn-end' && !!sessionId && !!event.nativeTurnId && !!store.row(
        `SELECT 1 FROM turns t JOIN local_turn_state l ON l.conversationId=t.id
         WHERE t.sessionId=? AND t.nativeKey=turn_key(?) AND l.promptAt IS NOT NULL AND t.completedAt IS NULL`,
        sessionId,event.nativeTurnId);
}

function cliFinalRecords(event: AgentEvent): TraceInput[] | undefined {
    const hook = object(event.raw), key = event.nativeTurnId;
    if (!key || hook.client !== 'CLI' || hook.agent_type !== 'cli' || hook.agent_id
        || hook.is_truncation_recovery !== false
        || typeof hook.final_stop_reason !== 'string' || !['completed','failed','cancelled','interrupted'].includes(hook.final_stop_reason)) return;
    const records: TraceInput[] = [];
    const cwd = resolve(event.cwd);
    for (const input of event.records ?? []) {
        const raw = object(input.raw), data = object(raw.providerData);
        if (raw.type === 'unparsed' && records.length || raw.type === 'acp-terminal-state' && raw.requestId === key) return;
        if (data.conversationRequestId !== key || !['message','function_call','function_call_result'].includes(String(raw.type))) continue;
        const sourceCwd = textField(raw,'cwd');
        if (raw.sessionId !== event.nativeSessionId || !sourceCwd || resolve(sourceCwd)!==cwd || !textField(raw,'id')) return;
        if (records.length === 0) {
            if (raw.type !== 'message' || raw.role !== 'user' || data.startsNewUserRequest !== undefined) return;
        } else if (raw.role === 'user' || raw.parentId !== object(records.at(-1)!.raw).id) return;
        const sourceId = workBuddySource(raw);
        const record = sourceId && taskRecord(input,key,sourceId);
        if (!record || !record.message?.chat_time) return;
        records.push(record);
    }
    if (hook.final_stop_reason === 'completed' && !markFinal(records)) return;
    return records;
}

export function workBuddyBoundary(raw:Record<string,unknown>, event:AgentEvent['event']) {
    const nativeTurnId = event==='session-end' ? undefined : textField(raw,'generation_id');
    if (event==='turn-start' && !nativeTurnId) event='trace-available';
    return {event,nativeTurnId};
}

export function workBuddyHook(event: AgentEvent, name: string): AgentEvent {
    const raw = object(event.raw);
    delete raw.last_assistant_message;
    if (name === 'UserPromptSubmit' && raw.client === 'CLI' && raw.is_internal_continuation !== false)
        return {...event,event:'trace-available',nativeTurnId:undefined,records:[]};
    // Stop can still request a continuation. Only FinalStop owns the CLI close.
    if (name === 'Stop' && raw.client === 'CLI' && raw.agent_type === 'cli')
        return {...event,event:'trace-available',records:[]};
    if (name === 'FinalStop') {
        const records = cliFinalRecords(event);
        if (records) raw.status = raw.final_stop_reason;
        return {...event,event:records ? 'turn-end' : 'trace-available',records:records ?? []};
    }
    const reader = new WorkBuddyTranscript(event.nativeSessionId);
    for (const record of event.records ?? []) reader.add(record);
    const turns = [...reader.turns()].filter(turn=>event.event!=='turn-end'||!event.nativeTurnId||turn.key===event.nativeTurnId);
    if (turns.some(turn=>turn.invalid)) raw.workBuddyConflict=true;
    return {...event,records:turns.flatMap(turn=>turn.records)};
}

export function workBuddyInputs(event: AgentEvent) {
    const records=event.records?.filter(r=>r.nativeTurnId && r.message?.chat_time
        && r.sourceId===workBuddySource({...object(r.raw),sessionId:event.nativeSessionId,
            callId:r.message.tool_call_id ?? object(r.message.tool_calls?.[0]).id}));
    return {key:event.nativeTurnId,records};
}

export function captureWorkBuddyTurn(store: Store, sessionId: string, event: AgentEvent,
    {records,receivedAt,outcome}: {records:TraceInput[];receivedAt:string;outcome?:Outcome}) {
    const raw = object(event.raw), key = event.nativeTurnId;
    if (raw.workBuddyConflict) store.diagnostic('WorkBuddy: inconsistent or missing native identity in '+event.nativeSessionId);
    if (event.event==='turn-start') store.db.prepare(`UPDATE local_turn_state SET captureStatus='incomplete'
        WHERE captureStatus IS NULL AND conversationId=(SELECT id FROM turns WHERE sessionId=? AND nativeKey=turn_key(?))`).run(sessionId,key!);
    if (records.length) store.capture(sessionId,records);
    if (raw.hook_event_name==='FinalStop') {
        store.finalizeTurn(sessionId,key,receivedAt,outcome);
        return;
    }
    const completed = new Set(records.filter(r=>object(r.raw).workBuddyEnd).map(r=>r.nativeTurnId!));
    if ((event.event==='turn-end' || event.event==='session-end') && key) {
        store.startTurn(sessionId,key,false);
        completed.add(key);
    }
    for (const id of completed) store.finalizeTurn(sessionId,id,receivedAt);
}

export function workBuddyCompletion(record:TraceInput,prior:Record<string,unknown>,stored:Message) {
    const raw=object(record.raw);
    return raw.status==='completed' && prior.status!=='completed'
        || raw.type==='function_call_result' && prior.status==='incomplete' && record.message?.isError===true && !stored.isError
        || !!raw.workBuddyEnd && prior.workBuddyEnd!==raw.workBuddyEnd;
}

export function workBuddyState(messages:Message[],raw:Record<string,unknown>) {
    const end=String(raw.workBuddyEnd);
    return {outcome:['failed','cancelled','interrupted'].includes(end)?end:undefined,
        gap:raw.type?workBuddyGap(messages,raw):null};
}

export function restoreWorkBuddyTurn(store:Store,host:Pick<AgentEvent,'agentType'|'nativeSessionId'|'cwd'>,
    turn:NativeTurn,start:string,sessionId?:string) {
    if (turn.records.some(r=>r.nativeTurnId!==turn.key || !r.message?.chat_time || r.message.chat_time<start
        || store.isExpiredRecord(host.agentType,host.nativeSessionId,r))) return;
    sessionId ??= store.registerSession(host).id;
    store.capture(sessionId,turn.records.map(r=>({...r,receivedAt:null})));
    store.finalizeTurn(sessionId,turn.key,turn.completedAt,turn.outcome);
}
