import { createHash } from 'node:crypto';
import type { AgentEvent, TraceInput, Message } from '../adapters/types.ts';
import { isoTime, object } from '../adapters/_shared/transcript.ts';
import { stripImages } from '../adapters/_shared/image-content.ts';
import { filterBindRecords } from '../adapters/_shared/bind-records.ts';
import { workBuddySource } from '../adapters/workbuddy/normalize.ts';
import { orderCursorTraces } from '../adapters/cursor-cli/source.ts';
import type { Store, Session } from './store.ts';

type Fragment = { records: TraceInput[]; terminal: boolean; receivedAt: string; outcome?: 'cancelled'|'failed'|'interrupted' };

// A receipt may join one open prompt in the same installation. If two are
// possible, keep the fragment unassigned until native evidence is available.
function owner(store: Store, sessionId: string, since: string, at: string) {
    const candidates = store.rows(`SELECT u.nativeKey FROM turns u JOIN local_turn_state l ON l.conversationId=u.id
        WHERE u.sessionId=? AND u.completedAt IS NULL AND l.promptAt BETWEEN ? AND ? LIMIT 2`, sessionId,since,at);
    return candidates.length === 1 ? String(candidates[0]!.nativeKey) : undefined;
}

function apply(store: Store, session: Session, part: Fragment, key?: string) {
    const records = part.records.map(record=>({...record,nativeTurnId:record.nativeTurnId ?? key}));
    if (records.length) store.capture(session.id,records);
    if (!part.terminal) return;
    const keys = new Set(records.flatMap(record=>record.nativeTurnId ? [record.nativeTurnId] : []));
    if (key) keys.add(key);
    for (const id of keys) {
        if (!records.length) store.startTurn(session.id,id,false);
        store.finalizeTurn(session.id,id,part.receivedAt,id===key ? part.outcome : undefined);
    }
}

export function captureTurn(store: Store, event: AgentEvent, live: boolean) {
    const {agentType,nativeSessionId,cwd} = event;
    const key = agentType==='workbuddy' ? event.nativeTurnId : event.nativeTurnId ?? event.turnKey;
    if (agentType==='workbuddy' && event.event==='turn-start' && !key) return;
    if (event.event==='turn-start' && !key?.trim()) throw new Error('A reliable user-turn boundary is required');
    const find = (id: string) => store.row('SELECT id FROM sessions WHERE agentType=? AND nativeSessionId=?',agentType,id);
    const known = find(nativeSessionId);
    const prior = known ?? (event.parentNativeSessionId && find(event.parentNativeSessionId));
    const scope = prior ? store.memory.localSession(store.session(String(prior.id))!) : store.memory.local(agentType,cwd,true,nativeSessionId);
    if (!scope) return;
    const raw = object(event.raw);
    const receivedAt = isoTime(raw.createdAt) ?? new Date().toISOString();
    // Only accept timed WorkBuddy records with a verifiable native source.
    const inputs = agentType==='workbuddy' ? event.records?.filter(r=>r.nativeTurnId && r.message?.chat_time
        && r.sourceId===workBuddySource({...object(r.raw),sessionId:nativeSessionId,
            callId:r.message.tool_call_id ?? object(r.message.tool_calls?.[0]).id})) : event.records;
    const records = store.admittedTraces(agentType,scope.id,inputs ?? []).map(record=>({
        ...record,receivedAt:isoTime(object(record.raw).createdAt) ?? record.receivedAt ?? (live || raw.createdAt ? receivedAt : null)
    }));
    const terminal = event.event==='turn-end' || event.event==='session-end';
    if (!known && event.event!=='turn-start' && !records.length && !(terminal && key)) return;
    const status = String(raw.status ?? raw.stop_reason ?? raw.reason ?? '').toLowerCase();
    const part: Fragment = {records,terminal,receivedAt,outcome:['cancelled','canceled','aborted'].includes(status) ? 'cancelled'
        : ['failed','error'].includes(status) ? 'failed' : status==='interrupted' ? 'interrupted' : undefined};
    store.db.exec('SAVEPOINT capture_fragment');
    try {
        const session = store.registerSession(event);
        if (event.event==='turn-start') {
            const turn = store.startTurn(session.id,key!,live);
            store.db.prepare(`INSERT INTO local_turn_state(conversationId,promptAt) VALUES(?,?)
                ON CONFLICT(conversationId) DO UPDATE SET promptAt=min(coalesce(promptAt,excluded.promptAt),excluded.promptAt)`).run(turn.id,receivedAt);
        }
        if (agentType==='workbuddy') {
            if (raw.workBuddyConflict) store.diagnostic('WorkBuddy: inconsistent or missing native identity in '+nativeSessionId);
            if (event.event==='turn-start') store.db.prepare(`UPDATE local_turn_state SET captureStatus='incomplete'
                WHERE captureStatus IS NULL AND conversationId=(SELECT id FROM turns WHERE sessionId=? AND nativeKey=turn_key(?))`).run(session.id,key!);
            if (records.length) store.capture(session.id,records);
            // Stop can register a gap. Only terminal evidence from the native request closes it.
            const completed = new Set(records.filter(r=>object(r.raw).workBuddyEnd).map(r=>r.nativeTurnId!));
            if (terminal && key) {
                store.startTurn(session.id,key,false);
                completed.add(key);
            }
            for (const id of completed) store.finalizeTurn(session.id,id,receivedAt);
        } else if (event.event==='turn-start') {
            apply(store,session,part,key);
            for (const row of store.rows('SELECT * FROM pending_fragments WHERE sessionId=? AND receivedAt>=? ORDER BY receivedAt,rowid',session.id,receivedAt)) {
                const match = owner(store,session.id,scope.enabledAt,String(row.receivedAt));
                if (!match) continue;
                apply(store,session,JSON.parse(String(row.body)),match);
                store.db.prepare('DELETE FROM pending_fragments WHERE sessionId=? AND sourceId=?').run(session.id,String(row.sourceId));
            }
        } else {
            const match = key ?? owner(store,session.id,scope.enabledAt,receivedAt);
            if (!match && !session.parentNativeSessionId && records.some(record=>!record.nativeTurnId)) {
                const body = JSON.stringify({...part,records:stripImages(filterBindRecords(records))});
                store.db.prepare('INSERT OR IGNORE INTO pending_fragments VALUES(?,?,?,?)')
                    .run(session.id,createHash('sha256').update(body).digest('hex'),receivedAt,body);
            } else {
                apply(store,session,part,match);
                if (!match && terminal && session.parentNativeSessionId && records.some(r=>!r.nativeTurnId))
                    store.finalizeTurn(session.id,undefined,receivedAt,part.outcome);
            }
            if (live && event.event==='session-end' && !key)
                for (const turn of store.rows('SELECT nativeKey FROM turns WHERE sessionId=? AND completedAt IS NULL',session.id))
                    store.finalizeTurn(session.id,String(turn.nativeKey),receivedAt,part.outcome);
        }
        const current = store.session(session.id)!;
        store.db.exec('RELEASE capture_fragment');
        return {sessionId:current.id,conversationId:current.currentTurnId};
    } catch (error) {
        store.db.exec('ROLLBACK TO capture_fragment; RELEASE capture_fragment');
        throw error;
    }
}

export function isAnswer(message: Message) {
    if (message.role!=='assistant' || message.tool_calls?.length || message.phase==='commentary' || message.phase==='analysis'
        || ['analysis','agent_event','agent_message','commentary'].includes(String(message.channel))) return false;
    return typeof message.content==='string' ? !!message.content.trim() : !!message.content?.some(item=>
        typeof item==='string' ? !!item.trim() : ['text','output_text'].includes(String(object(item).type)) && !!String(object(item).text ?? '').trim());
}

export function captureGap(messages: Message[], child = false) {
    if (!child && !messages.some(message=>message.role==='user')) return 'missing_user';
    return messages.some(isAnswer) ? null : 'missing_assistant';
}

// Reconcile only proven identities. A source that is still being written, or one
// whose records disagree with an existing receipt, cannot replace a local turn.
export function restoreNativeTurn(store: Store, host: Pick<AgentEvent,'agentType'|'nativeSessionId'|'cwd'>,
    turn: {key:string;records:TraceInput[];completedAt:string;missingCompletionTime?:boolean;outcome?:Fragment['outcome']}, start:string) {
    const {agentType,nativeSessionId,cwd} = host;
    if (turn.missingCompletionTime || turn.completedAt < start || !turn.key) return;
    if (agentType==='workbuddy') {
        const known = store.row('SELECT cwd FROM sessions WHERE agentType=? AND nativeSessionId=?',agentType,nativeSessionId);
        if (known && known.cwd!==cwd || turn.records.some(r=>r.nativeTurnId!==turn.key || !r.message?.chat_time || r.message.chat_time<start
            || store.isExpiredRecord(agentType,nativeSessionId,r))) return;
        const session = store.registerSession({agentType,nativeSessionId,cwd});
        store.capture(session.id,turn.records.map(r=>({...r,receivedAt:null})));
        store.finalizeTurn(session.id,turn.key,turn.completedAt,turn.outcome);
        return;
    }
    if (turn.outcome) return;
    const records = filterBindRecords(turn.records).flatMap(record=>stripImages(record) ?? []);
    if (!records.length || records.some(r=>!r.message?.chat_time || r.message.chat_time < start
        || store.isExpiredRecord(agentType,nativeSessionId,r)) || captureGap(records.map(r=>r.message!))) return;
    const known = store.row('SELECT id,cwd FROM sessions WHERE agentType=? AND nativeSessionId=?',agentType,nativeSessionId);
    if (known && known.cwd!==cwd) return;
    const ids = records.map(r=>r.sourceId);
    const matches = known ? store.rows(`SELECT u.*,l.outcome,l.captureStatus FROM turns u LEFT JOIN local_turn_state l ON l.conversationId=u.id
        WHERE u.sessionId=? AND (u.nativeKey=turn_key(?) OR u.id IN
        (SELECT conversationId FROM traces WHERE sessionId=? AND sourceId IN (SELECT source_key(value) FROM json_each(?))))`,
        String(known.id),turn.key,String(known.id),JSON.stringify(ids)) : [];
    const prior = matches[0];
    if (matches.length>1 || prior?.outcome || prior?.captureStatus==='complete') return;
    if (prior) {
        const id = String(prior.id);
        if (store.batchForTurn(id) || store.row(`SELECT 1 FROM traces t WHERE t.conversationId=? AND (t.batchId IS NOT NULL
            OR EXISTS(SELECT 1 FROM batch_traces b WHERE b.traceId=t.id)
            OR t.sourceId NOT IN (SELECT source_key(value) FROM json_each(?)))`,id,JSON.stringify(ids))) return;
    }
    const key = String(prior?.nativeKey ?? turn.key);
    store.db.exec('SAVEPOINT native_restore');
    try {
        const session = store.registerSession({agentType,nativeSessionId,cwd});
        if (prior) store.db.prepare('DELETE FROM traces WHERE conversationId=?').run(String(prior.id));
        const count = store.capture(session.id,records.map(r=>({...r,nativeTurnId:key,receivedAt:null})));
        if (count!==records.length) throw new Error('CAPTURE_NATIVE_CONFLICT');
        if (!prior?.completedAt) store.finalizeTurn(session.id,key,turn.completedAt);
        else store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(turn.completedAt,String(prior.id));
        store.db.exec('RELEASE native_restore');
    } catch (error) {
        store.db.exec('ROLLBACK TO native_restore; RELEASE native_restore');
        throw error;
    }
}

// An explicit turn ID can deliver the answer first. Move only a single proven
// prompt, preserving tool order and the order of turns in the page.
export function orderCaptured<T extends Record<string,unknown>>(input:T[]):T[] {
    const rows = orderCursorTraces(input);
    const first = new Map<string,number>(), users = new Map<string,number>();
    rows.forEach((row,index)=>{
        if (typeof row.conversationId!=='string' || row.canonicalSourceId) return;
        if (!first.has(row.conversationId)) first.set(row.conversationId,index);
        const message = typeof row.message==='string' ? JSON.parse(row.message) : row.message;
        if (object(message).role==='user') users.set(row.conversationId,users.has(row.conversationId) ? -1 : index);
    });
    for (const [id,index] of users) {
        const start = first.get(id)!;
        if (index<=start) continue;
        const user = rows[index]!;
        let slot = index;
        for (let i=index-1;i>=start;i--) if (rows[i]!.conversationId===id) { rows[slot]=rows[i]!; slot=i; }
        rows[start]=user;
    }
    return rows;
}
