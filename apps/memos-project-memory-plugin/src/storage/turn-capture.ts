import { sameBoundary, nativeConversation, awaitingNative, hookOutcome } from '../adapters/_shared/hook-messages.ts';
import { isAnswer } from '../adapters/_shared/message-content.ts';
import { createHash } from 'node:crypto';
import type { AgentEvent, TraceInput, Message } from '../adapters/types.ts';
import { isoTime, object } from '../adapters/_shared/transcript.ts';
import { compatibleResultGap } from '../adapters/_shared/tool-protocol.ts';
import { stripImages } from '../adapters/_shared/image-content.ts';
import { filterBindRecords } from '../adapters/_shared/bind-records.ts';
import { acceptWorkBuddyHook, captureWorkBuddyTurn, restoreWorkBuddyTurn, workBuddyInputs } from '../adapters/workbuddy/turn.ts';
import { orderCursorTraces } from '../adapters/cursor-cli/source.ts';
import type { Store, Session } from './store.ts';

export { isAnswer };

type Fragment = { records: TraceInput[]; terminal: boolean; receivedAt: string; outcome?: ReturnType<typeof hookOutcome> };

// A receipt may join one open prompt in the same installation. If two are
// possible, keep the fragment unassigned until native evidence is available.
function owner(store: Store, sessionId: string, since: string, at: string) {
    const candidates = store.rows(`SELECT u.nativeKey FROM turns u JOIN local_turn_state l ON l.conversationId=u.id
        WHERE u.sessionId=? AND u.completedAt IS NULL AND l.promptAt BETWEEN ? AND ? LIMIT 2`, sessionId,since,at);
    return candidates.length === 1 ? String(candidates[0]!.nativeKey) : undefined;
}

// Stable native sources identify an entire transcript slice across restarts.
function restoreOwners(store: Store, session: Session, records: TraceInput[]) {
    const prefix = session.agentType + ':' + session.nativeSessionId + ':';
    const slices = records.filter(r => r.nativeTurnId && r.sourceId.startsWith(prefix) &&
        (r.nativeTurnId.startsWith('transcript:') || session.agentType==='deepagents-dcode'));
    if (!slices.length) return records;
    const known = store.rows(`SELECT j.key AS idx,u.nativeKey FROM json_each(?) j
        JOIN traces t ON t.sessionId=? AND t.sourceId=source_key(j.value)
        JOIN turns u ON u.id=t.conversationId`,JSON.stringify(slices.map(r=>r.sourceId)),session.id);
    const owners = new Map<string,string|null>();
    for (const row of known) {
        const key = slices[Number(row.idx)]!.nativeTurnId!, existing = owners.get(key);
        owners.set(key, existing === undefined || existing === row.nativeKey ? String(row.nativeKey) : null);
    }
    // A delayed callback cannot claim a second slice when the original is
    // already anchored. Keep an uncertain slice together under its own key.
    const claimed = new Set(owners.values());
    for (const record of slices) {
        const key = record.nativeTurnId!;
        if (owners.get(key)===null || !owners.has(key) && claimed.has(key))
            owners.set(key,'transcript:'+record.sourceId);
    }
    return records.map(record=>{
        const owner = record.nativeTurnId && owners.get(record.nativeTurnId);
        return owner && record.sourceId.startsWith(prefix) ? {...record,nativeTurnId:owner} : record;
    });
}

function reconcileHookMessages(store: Store, session: Session, records: TraceInput[]) {
    const agent = session.agentType;
    const prefix = agent + ':' + session.nativeSessionId + ':';
    // The same boundary may arrive on either side of a restart. Compare
    // only opposite sources in this session, turn and role, never prose
    // within one stream. A conflicting message ID vetoes the match.
    const byTurn = new Map<string, TraceInput[]>();
    const callback = (r: TraceInput) => ['UserPromptSubmit','Stop'].includes(String(object(r.raw).hook_event_name))
        && r.sourceId.startsWith('hook:'+session.nativeSessionId+':');
    const hookTurns = new Set<string>();
    for (const r of records) {
        if (!r.nativeTurnId || !r.message || r.message.role!=='user' && !isAnswer(r.message)) continue;
        if (callback(r)) hookTurns.add(r.nativeTurnId);
        else if (!r.sourceId.startsWith(prefix)) continue;
        const group = byTurn.get(r.nativeTurnId) ?? [];
        group.push(r);
        byTurn.set(r.nativeTurnId,group);
    }
    if (!byTurn.size) return;
    const prior = store.rows(`SELECT t.sourceId,t.message,t.raw,u.nativeKey
        FROM turns u JOIN traces t ON t.conversationId=u.id
        WHERE u.sessionId=? AND u.nativeKey IN (SELECT turn_key(value) FROM json_each(?))
        AND (u.nativeKey IN (SELECT turn_key(value) FROM json_each(?))
            OR json_extract(t.raw,'$.hook_event_name') IN ('UserPromptSubmit','Stop'))
        AND json_extract(t.message,'$.role') IN ('user','assistant')`,
        session.id,JSON.stringify([...byTurn.keys()]),JSON.stringify([...hookTurns]));
    // Match in both directions before changing any source IDs. Neither two
    // native rows nor two callbacks may consume a single piece of evidence.
    const pairs = new Map<TraceInput,TraceInput|null>();
    for (const row of prior) {
        const saved:TraceInput = {sourceId:String(row.sourceId),nativeTurnId:String(row.nativeKey),
            message:JSON.parse(String(row.message)),raw:JSON.parse(String(row.raw))};
        const hook = callback(saved);
        if (!hook && !saved.sourceId.startsWith(prefix)) continue;
        const matches = byTurn.get(saved.nativeTurnId!)?.filter(r => callback(r)!==hook &&
            (hook ? sameBoundary(agent,r,saved) : sameBoundary(agent,saved,r)));
        if (matches?.length !== 1) continue;
        const incoming = matches[0]!;
        pairs.set(incoming,pairs.has(incoming) ? null : saved);
    }
    for (const [incoming,saved] of pairs) {
        if (!saved) continue;
        incoming.sourceId = saved.sourceId;
        // Use the persisted body for Store.restoreTrace's strict clock repair.
        // A native wrapper (e.g. Grok user_query) is not part of the prompt.
        if (callback(saved) && incoming.message?.chat_time && !saved.message!.chat_time) {
            incoming.message = {...saved.message!,chat_time:incoming.message.chat_time};
            incoming.raw = saved.raw;
        }
    }
}

function apply(store: Store, session: Session, part: Fragment, key?: string) {
    const records = part.records.map(record=>({...record,nativeTurnId:record.nativeTurnId ?? key}));
    if (records.length) {
        reconcileHookMessages(store,session,records);
        store.capture(session.id,records);
    }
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
    const known = store.sessionForEvent(event);
    if (agentType==='workbuddy' && !acceptWorkBuddyHook(store,known?.id,event)) return;
    const {key,records:source} = agentType==='workbuddy' ? workBuddyInputs(event)
        : {key:event.nativeTurnId ?? event.turnKey,records:event.records};
    if (event.event==='turn-start' && !key?.trim()) throw new Error('A reliable user-turn boundary is required');
    const previous = known ?? (event.parentNativeSessionId ? store.sessionForEvent({agentType,nativeSessionId:event.parentNativeSessionId}) : undefined);
    const root = !event.parentNativeSessionId && !previous?.parentNativeSessionId;
    // Some hosts replay the entire turn from a terminal hook without a preceding prompt.
    const standalone = root && known && known.cwd !== cwd && event.event !== 'turn-start' && key
        && !store.row('SELECT 1 FROM turns WHERE sessionId=? AND nativeKey=turn_key(?)',known.id,key);
    let scope = previous && !(root && event.event==='turn-start' || standalone)
        ? store.memory.localSession(previous) : store.memory.local(agentType,cwd,true,agentType==='antigravity-app' ? nativeSessionId : undefined);
    if (!scope) {
        const session = previous;
        const project = session && store.memory.get(session.objectId);
        const reason = !cwd ? 'cwd_missing' : !store.memory.configured(agentType) ? 'agent_disconnected'
            : project ? store.directoryIssue(project.projectId) ?? 'session_project_mismatch' : 'project_unresolved';
        store.uploads.report(reason,{agentType,nativeSessionId,cwd,sessionId:session?.id});
        // An installed Agent can still finish its known local turn between a
        // rename and rediscovery. Upload authorization is checked independently.
        const enabledAt = reason === 'directory-unavailable' && known && session?.cwd === cwd
            && event.event !== 'turn-start' && store.memory.captureStart(agentType);
        if (!enabledAt || !project) return;
        scope = {...project,enabledAt};
    }
    const raw = object(event.raw);
    const receivedAt = isoTime(raw.createdAt) ?? new Date().toISOString();
    let inputs = source ?? [];
    if (known && inputs.length) inputs = restoreOwners(store,known,inputs);
    const nativeStop = event.event==='turn-end' && nativeConversation(event);
    if (nativeStop) inputs = key ? inputs.filter(record=>record.nativeTurnId===key) : [];
    const records = store.admittedTraces(agentType,scope.id,inputs).map(record=>({
        ...record,receivedAt:isoTime(object(record.raw).createdAt) ?? record.receivedAt ?? (live || raw.createdAt ? receivedAt : null)
    }));
    const pending = nativeStop && awaitingNative({...event,records:inputs});
    const terminal = !pending && (event.event==='turn-end' || event.event==='session-end');
    if (!known && event.event!=='turn-start' && !records.length && !(terminal && key)) return;
    const closeSession = event.event==='session-end' && root;
    const part: Fragment = {records,terminal:terminal&&!closeSession,receivedAt,outcome:hookOutcome(event)};
    store.db.exec('SAVEPOINT capture_fragment');
    try {
        const session = store.registerSession(event);
        if (standalone && key) store.startTurn(session.id,key,false,scope.id);
        if (event.event==='turn-start') {
            const turn = store.startTurn(session.id,key!,live);
            store.db.prepare(`INSERT INTO local_turn_state(conversationId,promptAt) VALUES(?,?)
                ON CONFLICT(conversationId) DO UPDATE SET promptAt=min(coalesce(promptAt,excluded.promptAt),excluded.promptAt)`).run(turn.id,receivedAt);
        }
        if (agentType==='workbuddy') {
            captureWorkBuddyTurn(store,session.id,event,part);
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
            if (closeSession || live && event.event==='session-end' && !key) {
                // SessionEnd is not proof that an outstanding native Stop has
                // flushed. A keyed end must not complete other open requests.
                const targets = key ? new Set([key]) : live ? undefined : new Set(records.map(r=>r.nativeTurnId??match));
                const open = store.rows(`SELECT u.nativeKey FROM turns u LEFT JOIN local_turn_state l ON l.conversationId=u.id
                    WHERE u.sessionId=? AND u.completedAt IS NULL AND l.gapReason IS NOT 'awaiting_native'`,session.id);
                for (const turn of open) {
                    const id = String(turn.nativeKey);
                    if (!targets || targets.has(id)) store.finalizeTurn(session.id,id,receivedAt,part.outcome);
                }
            }
        }
        if (pending && key) {
            const turn = store.startTurn(session.id,key,false);
            store.db.prepare(`INSERT INTO local_turn_state(conversationId,captureStatus,gapReason)
                SELECT id,'incomplete','awaiting_native' FROM turns WHERE id=? AND completedAt IS NULL
                ON CONFLICT(conversationId) DO UPDATE SET captureStatus='incomplete',gapReason='awaiting_native'`).run(turn.id);
        }
        const current = store.session(session.id)!;
        store.db.exec('RELEASE capture_fragment');
        if (!pending) return {sessionId:current.id,conversationId:current.currentTurnId};
    } catch (error) {
        store.db.exec('ROLLBACK TO capture_fragment; RELEASE capture_fragment');
        throw error;
    }
}

export function captureGap(messages: Message[], child = false) {
    if (!child && !messages.some(message=>message.role==='user')) return 'missing_user';
    return compatibleResultGap(messages) ?? (messages.some(isAnswer) ? null : 'missing_assistant');
}

// Reconcile only proven identities. A source that is still being written, or one
// whose records disagree with an existing receipt, cannot replace a local turn.
export type NativeTurn = {key:string;records:TraceInput[];completedAt:string;missingCompletionTime?:boolean;outcome?:Fragment['outcome']};
export function restoreNativeTurn(store: Store, host: Pick<AgentEvent,'agentType'|'nativeSessionId'|'cwd'>,
    turn: NativeTurn, start:string) {
    const {agentType,nativeSessionId,cwd} = host;
    if (turn.missingCompletionTime || turn.completedAt < start || !turn.key) return;
    const known = store.sessionForEvent({...host,nativeTurnId:turn.key});
    if (known) {
        const scope = store.memory.get(known.objectId);
        if (!scope || !store.memory.ownsDirectory({...known,cwd},scope)) {
            store.uploads.report('history_source_mismatch',{sessionId:known.id,scopeId:known.objectId,cwd});
            return;
        }
    }
    if (agentType==='workbuddy') return restoreWorkBuddyTurn(store,host,turn,start,known?.id);
    if (turn.outcome) return;
    const records = filterBindRecords(turn.records).flatMap(record=>stripImages(record) ?? []);
    if (!records.length || records.some(r=>!r.message?.chat_time || r.message.chat_time < start
        || store.isExpiredRecord(agentType,nativeSessionId,r)) || captureGap(records.map(r=>r.message!))) return;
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
        const session = known ?? store.registerSession(host);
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
