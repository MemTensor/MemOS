import { sidebarAgent } from '../adapters/_shared/sidebar-project.ts';
import { sourceCutoff } from '../storage/source-retention.ts';
import { integrations } from '../adapters/registry.ts';
import { DirectoryConflict } from '../storage/directory-identity.ts';
import { restoreNativeTurn, isAnswer, orderCaptured, captureGap } from '../storage/turn-capture.ts';
import { orderTurnTraces } from '../storage/trace-order.ts';
import { encodeTraceRaw, readTrace } from '../storage/trace-content.ts';
import { createHash } from 'node:crypto';
import { filterBindRecords, isTraceControl } from '../adapters/_shared/bind-records.ts';
import { hasTaskContent } from '../adapters/_shared/message-content.ts';
import { open, readFile, readdir, stat } from 'node:fs/promises';
import { homedir } from 'node:os';
import { basename, dirname, join, resolve, sep, isAbsolute } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import { isoTime, object, transcriptLines, transcriptRows, sourceRow, textField } from '../adapters/_shared/transcript.ts';
import { createClaudeCompactionFilter } from '../adapters/claude-code/compaction.ts';
import { isInternalTranscriptRecord, normalizeTaskTrace } from '../adapters/_shared/task-trace.ts';
import { stripImages } from '../adapters/_shared/image-content.ts';
import { matchesCodexChild, readCodexRollout } from '../adapters/codex-cli/rollout.ts';
import type { CodexSnapshot } from '../adapters/codex-cli/types.ts';
import { openCodeSource, openCodeSources, ownsOpenCodeSource } from '../adapters/opencode/history.ts';
import type { TraceInput } from '../adapters/types.ts';
import type { Store } from '../storage/store.ts';
import type { MemoryScope } from '../storage/memory-scopes.ts';
import { sourceFiles, sourceHeader, type CodexCaptureOptions } from './codex-capture.ts';
import { workbuddyConfigDir } from '../adapters/workbuddy/paths.ts';
import { primeSources, readPrimeSession } from '../adapters/prime-agent/sessions.ts';
import { primeIdle, primeStatus } from '../adapters/prime-agent/capture.ts';

import { DoubaoHost, type CompletedDoubaoTurn } from '../adapters/doubao-work/host.ts';
import { doubaoSessionsPath, readDoubaoTurn } from '../adapters/doubao-work/capture.ts';
import { adapterInstalled } from '../adapters/installer.ts';
import { profile as doubaoProfile } from '../adapters/doubao-work/profile.ts';

import type { HistoryRecord } from '../storage/deliveries.ts';
import { historyTime as dshTime } from '../adapters/deepseek-harness/history.ts';
import { historyTime as piTime } from '../adapters/pi/history.ts';
import { historyTime as claudeTime } from '../adapters/claude-code/history.ts';
import { historyTime as kimiTime } from '../adapters/kimi-code/history.ts';
import { KimiTranscript } from '../adapters/kimi-code/turn.ts';
import { WorkBuddyTranscript } from '../adapters/workbuddy/turn.ts';
import { historyTime as workbuddyTime } from '../adapters/workbuddy/normalize.ts';

const historyTimes: Record<string, (raw: Record<string, unknown>) => string | undefined> = {
    'deepseek-harness': dshTime, 'pi': piTime, 'claude-code': claudeTime, 'kimi-code': kimiTime,
};

const fileAgents = [...integrations.keys(),...Object.keys(historyTimes),'workbuddy','opencode-v1','opencode-v2'];
type Source = { path: string; nativeSessionId: string; cwd: string; readerIdentity?: string; startedAt?: string; parentNativeSessionId?: string; doubao?: CompletedDoubaoTurn[]; modifiedAt?: number; latestCompletedAt?: string };
type RecoveryTarget = { agentType:'workbuddy'; sources:(Source & {start:string})[] }
    | { agentType:'kimi-code'; turns:Map<string,Set<string>> };
type HistoricalTurn = { outcome?: 'cancelled'|'failed'|'interrupted'; key: string; records: TraceInput[]; completedAt: string; missingCompletionTime?: boolean };
type SessionTurn = HistoricalTurn & { source?: Source; localId?: string };
export type SelectedHistoryTurn = { sessionId: string; turnKey: string; completedAt: string; digest: string | [nativeSessionId: string, sourceId: string, hash: string][]; localId?: string; sources?: Source[] };

/** Select completed history into a frozen manifest, then import only validated automatic selections. */
export class HistoryService {
    private closed = false;
    close() { this.closed = true; }
    private doubao?: DoubaoHost;
    private kimiIndex?: { revision:string; sessions:Map<string,Source> };
    private store: Store;
    private options: CodexCaptureOptions & { home?: string };
    constructor(store: Store, options: CodexCaptureOptions & { home?: string } = {}) { this.store = store; this.options = options; }
    private active(scopeId: string, expected?: MemoryScope): MemoryScope {
        if (this.closed) throw new Error('历史扫描已停止');
        const scope = this.store.memory.get(scopeId);
        if (!scope?.spaceIds.length) throw new Error('项目尚未绑定 Space');
        if (!this.store.memory.configured(scope.agentType)) throw new Error('Agent 接入已断开');
        if (scope.agentType === 'doubao-work' && (!scope.enabledAt || !this.store.matchesConnection(scope.connectionId))) throw new Error('豆包工作项目绑定已失效');
        if (this.store.directoryIssue(scope.projectId)) throw new Error('项目目录已变化，历史读取已停止');
        if (expected && (scope.enabledAt !== expected.enabledAt || scope.root !== expected.root)) throw new Error('项目绑定已变化，历史读取已停止');
        return scope;
    }
    private nativeHistoryAvailable(agentType: string) {
        return fileAgents.includes(agentType) || ['codex-cli','prime-agent','doubao-work'].includes(agentType);
    }
    /** Read just the native files belonging to one owning session, including Codex subagents. */
    private async sessionTurns(scope: MemoryScope, sources: Source[], cutoff: string, verifySources: boolean, selected?: ReadonlySet<string>) {
        const turns = new Map<string, SessionTurn>();
        const snapshots = scope.agentType === 'codex-cli' ? await this.codex({sources, cutoff}, scope) : [];
        if (scope.agentType === 'codex-cli') {
            // Native owner order is authoritative for the order of rounds; child records attach to that round.
            snapshots.sort((a, b) => Number(b.sourceKind === 'user') - Number(a.sourceKind === 'user'));
            for (const snapshot of snapshots) for (const turn of snapshot.turns) {
                const current: SessionTurn = turns.get(turn.rootTurnId) ?? {key:turn.rootTurnId, completedAt:turn.completedAt!, records:[]};
                if (turn.completedAt! > current.completedAt) current.completedAt = turn.completedAt!;
                for (const record of turn.records) current.records.push({...record, sourceId:'codex:v2:'+JSON.stringify([record.originSessionId,record.sourceId])});
                turns.set(current.key, current);
            }
        } else for (const source of sources) {
            if (verifySources && !await this.sameSource(scope, source)) continue;
            for await (const turn of this.turns(scope, source, cutoff)) if(!selected || selected.has(turn.key)) turns.set(turn.key, {...turn, source});
        }
        this.active(scope.id, scope);
        return {turns,snapshots};
    }
    private async sameSource(scope: MemoryScope, source: Source) {
        if (this.store.memory.resolve(scope.agentType, source.cwd, true, source.nativeSessionId)?.id !== scope.id) return false;
        if (integrations.has(scope.agentType)) return true; // The native reader verifies ownership immediately before replay.
        if (scope.agentType === 'prime-agent') return true; // readPrimeSession verifies both the session and cwd.
        if (scope.agentType === 'kimi-code') {
            const current = (await this.kimiSources()).get(source.nativeSessionId);
            return current?.path === source.path && current.cwd === source.cwd;
        }
        if (source.doubao) {
            if (!await adapterInstalled(doubaoProfile,{home:this.options.home})) return false;
            this.doubao ??= new DoubaoHost(this.options.home);
            await this.doubao.refresh();
            const current = new Map(this.doubao.completed(source.nativeSessionId).map(turn=>[turn.questionId,turn]));
            return source.doubao.every(turn=>{
                const now = current.get(turn.questionId);
                return now?.root === scope.root && now.answerId === turn.answerId && now.startedAt === turn.startedAt && now.endedAt === turn.endedAt;
            });
        }
        if (scope.agentType.startsWith('opencode-')) return ownsOpenCodeSource(scope.agentType,this.options,source);
        const header = await this.header(source.path);
        for (const line of header.split('\n')) {
            let row; try {row = object(JSON.parse(line));} catch {continue;}
            const cwd = textField(row,'cwd');
            if (cwd) return resolve(cwd) === source.cwd && textField(row,'sessionId','session_id','id') === source.nativeSessionId;
        }
        try {
            const meta = object(JSON.parse(await readFile(source.path.replace(/\.jsonl$/,'.meta.json'),'utf8')));
            const cwd = textField(meta, 'cwd');
            return !!cwd && resolve(cwd) === source.cwd && (textField(meta,'sessionId','session_id','id') ?? basename(source.path,'.jsonl')) === source.nativeSessionId;
        } catch (error) { if (object(error).code === 'ENOENT') return false; throw error; }
    }
    private storedTurn(scope: MemoryScope, sessionId: string, id: string): SessionTurn | undefined {
        if (sidebarAgent(scope.agentType) && this.store.memory.resolve(scope.agentType, scope.root, true, sessionId)?.id !== scope.id) return;
        const row = this.store.row(`SELECT s.id AS localSessionId,u.nativeKey,u.completedAt,r.captureStatus FROM turns u JOIN sessions s ON s.id=u.sessionId
            LEFT JOIN codex_rounds r ON r.conversationId=u.id LEFT JOIN local_turn_state l ON l.conversationId=u.id
            WHERE l.captureStatus IS NOT 'incomplete' AND l.outcome IS NULL AND (r.executionStatus IS NULL OR r.executionStatus='completed') AND u.id=? AND coalesce(u.scopeId,s.objectId)=? AND s.nativeSessionId=?
            AND u.completedAt IS NOT NULL`, id, scope.id, sessionId);
        if (row && scope.agentType !== 'codex-cli' && !this.store.memory.ownsDirectory(this.store.session(String(row.localSessionId),id)!,scope)) return;
        if (!row || row.captureStatus && row.captureStatus !== 'complete') return;
        const records = row.captureStatus
            ? this.store.codex.orderedRoundRecords(id).map(record => ({...record,sourceId:'codex:v2:'+record.sourceId}))
            : orderCaptured(this.store.rows('SELECT * FROM traces WHERE conversationId=? ORDER BY id',id)
                .map(record => ({...record, sourceId:String(record.sourceId), ...readTrace(record)})));
        return {key:String(row.nativeKey), completedAt:String(row.completedAt), localId:id, records:records as TraceInput[]};
    }
    private evidence(agentType: string, sessionId: string, turn: SessionTurn, cutoff: string, includeExpired = false) {
        const records: HistoryRecord[] = [];
        const digest = createHash('sha256'), seen = new Set<string>();
        let invalid = !!turn.outcome || !!turn.missingCompletionTime || !Number.isFinite(Date.parse(turn.completedAt));
        if (turn.source && captureGap(turn.records.flatMap(record=>record.message ?? []))) invalid=true;
        // Without a native file, individual fingerprints let a frozen manifest validate surviving
        // records after retention removes one message, regardless of how it was collected.
        const expired = new Map<string,TraceInput>();
        const local = turn.localId
            ? [] as [string, string, string][] : undefined;
        let first: string | undefined;
        for (const record of turn.records) {
            const message = record.message && stripImages(record.message);
            if (!message || isTraceControl(record) || !hasTaskContent(message) || seen.has(record.sourceId)) continue;
            seen.add(record.sourceId);
            const nativeSessionId = textField(object(record),'originSessionId') ?? sessionId;
            const encoded = JSON.stringify([record.sourceId,message]);
            digest.update(encoded);
            if (this.store.isExpiredRecord(agentType, nativeSessionId, record)) {
                if (!includeExpired || turn.localId) continue;
                expired.set(record.sourceId,record);
            }
            local?.push([nativeSessionId,record.sourceId,createHash('sha256').update(encoded).digest('hex')]);
            if (typeof message.chat_time !== 'string' || !Number.isFinite(Date.parse(message.chat_time)) || Date.parse(message.chat_time) > Date.parse(cutoff)) invalid = true;
            else first ??= message.chat_time;
            records.push({nativeSessionId,sourceId:record.sourceId});
        }
        return {records,digest:digest.digest('hex'),local,invalid,first,expired};
    }
    async selectTurns(scopeId: string, from: string, cutoff: string, limit: number, assertActive?: () => void, spaceId?: string): Promise<{turns:SelectedHistoryTurn[]; skipped:number}> {
        assertActive?.();
        const scope = this.active(scopeId), groups = new Map<string,Source[]>();
        type Ranked = SelectedHistoryTurn & {order:number};
        let selected: Ranked[] = [];
        let skipped = 0;
        const starts = new Map<string,string>();
        const recent = (a:Ranked,b:Ranked) => Date.parse(b.completedAt)-Date.parse(a.completedAt) || a.sessionId.localeCompare(b.sessionId) || b.order-a.order;
        const take = (item:Ranked) => {
            selected.push(item);
            if (selected.length >= limit*2) selected = selected.sort(recent).slice(0,limit);
        };
        for await (const {sessionId, sources: group, localId, latestCompletedAt} of this.sourceGroups(scope, assertActive)) {
            groups.set(sessionId,group);
            // A later copy of this session replaces its previous merged selection.
            selected = selected.filter(item => item.sessionId !== sessionId);
            const boundary = selected.length >= limit ? selected.sort(recent)[limit - 1]!.completedAt : undefined;
            if (latestCompletedAt && (Date.parse(latestCompletedAt) < Date.parse(from) || boundary && Date.parse(latestCompletedAt) < Date.parse(boundary))) continue;
            await new Promise<void>(resolve => setImmediate(resolve));
            assertActive?.();
            this.active(scopeId,scope);
            // Exclude already owned turns before applying the history limit. The
            // writer repeats the ownership check when it reserves a batch.
            const owned = new Set(spaceId && localId ? this.store.rows(`SELECT u.nativeKey,r.rootTurnId
                FROM turns u JOIN sessions s ON s.id=u.sessionId
                LEFT JOIN local_turn_state l ON l.conversationId=u.id LEFT JOIN codex_rounds r ON r.conversationId=u.id
                WHERE u.sessionId=? AND (coalesce(u.scopeId,s.objectId)<>? OR (l.uploadTargets IS NOT NULL AND NOT EXISTS(
                    SELECT 1 FROM json_each(l.uploadTargets) j WHERE l.connectionId=?
                    AND json_extract(j.value,'$.history')=1 AND json_extract(j.value,'$.spaceId')=?)))`,
                localId,scopeId,scope.connectionId,spaceId).flatMap(row=>[String(row.nativeKey),String(row.rootTurnId ?? row.nativeKey)]) : []);
            const turns = new Set<string>();
            const nativeTurns = scope.agentType==='codex-cli'
                ? (await this.sessionTurns(scope,group,cutoff,false)).turns.values() : this.groupTurns(scope,group,cutoff,assertActive);
            const nativeIds = new Set<string>();
            const native = new Map<string,{item:Ranked;time:string}>(), stored: typeof native = new Map();
            const sourceStart = group.find(source => source.nativeSessionId === sessionId)?.startedAt;
            let start: string | undefined;
            const consider = (turn:SessionTurn, list:typeof native) => {
                if (owned.has(turn.key)) return;
                const evidence = this.evidence(scope.agentType,sessionId,turn,cutoff,true);
                if (!evidence.records.length) return;
                if (evidence.invalid) { skipped++; return; }
                const time = evidence.first ?? turn.completedAt;
                if (!start || time < start) start = time;
                if (Date.parse(turn.completedAt) < Date.parse(from) || Date.parse(turn.completedAt) > Date.parse(cutoff)) return;
                list.set(turn.key,{time,item:{sessionId,turnKey:turn.key,completedAt:turn.completedAt,digest:evidence.local ?? evidence.digest,localId:turn.localId,
                    order:0}});
            };
            let index = 0;
            for await (const turn of nativeTurns) {
                turns.add(turn.key);
                if (++index % 64 === 0) { await new Promise<void>(resolve=>setImmediate(resolve)); assertActive?.(); this.active(scopeId,scope); }
                if (localId) for (const record of turn.records) nativeIds.add(record.sourceId);
                native.delete(turn.key);
                consider(turn,native);
            }
            if (localId) {
                const first = this.store.row("SELECT json_extract(message,'$.chat_time') AS time FROM traces WHERE sessionId=? ORDER BY id LIMIT 1",localId);
                if (first) {
                    const time = first.time;
                    if (typeof time === 'string' && Number.isFinite(Date.parse(time)) && (!start || time < start)) start = time;
                }
                // Local turn insertion order is the original capture order; receipt time is never used for chat_time.
                const rows = this.store.rows(`SELECT id,nativeKey FROM turns WHERE sessionId=?
                    AND julianday(completedAt) BETWEEN julianday(?) AND julianday(?) ORDER BY rowid`,localId,from,cutoff);
                for (const [index,row] of rows.entries()) {
                    if (index % 64 === 0) { await new Promise<void>(resolve=>setImmediate(resolve)); assertActive?.(); this.active(scopeId,scope); }
                    if (turns.has(String(row.nativeKey))) continue;
                    const turn = this.storedTurn(scope,sessionId,String(row.id));
                    if (turn && !turn.records.some(record=>nativeIds.has(record.sourceId))) consider(turn,stored);
                }
            }
            starts.set(sessionId,sourceStart ?? start ?? cutoff);
            let a=0, b=0;
            const nativeItems=[...native.values()],storedItems=[...stored.values()];
            while (a<nativeItems.length || b<storedItems.length) {
                const next = b===storedItems.length || a<nativeItems.length && nativeItems[a]!.time<=storedItems[b]!.time ? nativeItems[a++]! : storedItems[b++]!;
                next.item.order=a+b; take(next.item);
            }
        }
        selected = selected.sort(recent).slice(0,limit).sort((a,b)=>starts.get(a.sessionId)!.localeCompare(starts.get(b.sessionId)!)
            || a.sessionId.localeCompare(b.sessionId) || a.order-b.order);
        const turns: SelectedHistoryTurn[] = [], keys = new Map<string,Set<string>>();
        for (const item of selected) if (!item.localId) {
            const set = keys.get(item.sessionId) ?? new Set(); set.add(item.turnKey); keys.set(item.sessionId,set);
        }
        for (const {order:_order,...item} of selected) {
            const sessionKeys = keys.get(item.sessionId);
            if (sessionKeys) {
                item.sources = groups.get(item.sessionId)!.map(source=>source.doubao
                    ? {...source,doubao:source.doubao.filter(turn=>sessionKeys.has(turn.questionId))} : source);
                keys.delete(item.sessionId);
            }
            turns.push(item);
        }
        return {turns, skipped};
    }
    async readSelectedSources(scopeId: string, selected: SelectedHistoryTurn[], cutoff: string) {
        const scope = this.active(scopeId);
        const keys = new Set(selected.filter(item=>!item.localId).map(item=>item.turnKey));
        const sources = selected.find(item=>item.sources)?.sources ?? [];
        let native;
        try { native = await this.sessionTurns(scope,sources,cutoff,true,keys); }
        catch (error) {
            if (object(error).code !== 'ENOENT') throw error;
            return {turns:new Map<string,SessionTurn>(),snapshots:[]};
        }
        for (const key of native.turns.keys()) if (!keys.has(key)) native.turns.delete(key);
        native.snapshots = native.snapshots.map(snapshot=>({...snapshot,turns:snapshot.turns.filter(turn=>keys.has(turn.rootTurnId))}))
            .filter(snapshot=>snapshot.turns.length);
        return native;
    }
    async materializeSelected(scopeId: string, selected: SelectedHistoryTurn[], cutoff: string, assertActive?: () => void,
        readSources?: () => ReturnType<HistoryService['readSelectedSources']>, includeExpired = false) {
        assertActive?.();
        const records: HistoryRecord[] = [];
        if (!selected.length) return {records,skipped:0};
        const scope = this.active(scopeId), sessionId = selected[0]!.sessionId;
        if (selected.some(item=>item.sessionId!==sessionId)) throw new Error('历史上传每批只读取同一会话');
        const sources = selected.find(item=>item.sources)?.sources ?? [];
        const owner = this.store.row('SELECT id,objectId FROM sessions WHERE agentType=? AND nativeSessionId=?',scope.agentType,sessionId);
        const mismatch = sidebarAgent(scope.agentType)
            ? this.store.memory.resolve(scope.agentType, scope.root, true, sessionId)?.id !== scope.id
            : owner && owner.objectId !== scopeId && !this.store.row('SELECT 1 FROM turns WHERE sessionId=? AND scopeId=?',String(owner.id),scopeId);
        if (mismatch || sources.length && !sources.some(source=>source.nativeSessionId===sessionId
            && this.store.memory.resolve(scope.agentType,source.cwd,true,source.nativeSessionId)?.id===scopeId)) {
            this.store.uploads.report(mismatch ? 'history_session_mismatch' : 'history_source_mismatch',
                {scopeId,nativeSessionId:sessionId,cwd:sources.find(source=>source.nativeSessionId===sessionId)?.cwd});
            return {records,skipped:selected.length};
        }
        this.store.requireCaptureSpace();
        const native = await (readSources ? readSources() : this.readSelectedSources(scopeId,selected,cutoff));
        assertActive?.();
        this.active(scopeId,scope);
        if (sidebarAgent(scope.agentType) && this.store.memory.resolve(scope.agentType, scope.root, true, sessionId)?.id !== scope.id)
            return {records,skipped:selected.length};
        const accepted = new Map<string, {turn:SessionTurn; evidence:ReturnType<HistoryService['evidence']>}>();
        for (const [index,item] of selected.entries()) {
            if (index % 64 === 0) { await new Promise<void>(resolve=>setImmediate(resolve)); assertActive?.(); this.active(scopeId,scope); }
            const turn = item.localId ? this.storedTurn(scope,sessionId,item.localId) : native.turns.get(item.turnKey);
            if (!turn || turn.key!==item.turnKey || turn.completedAt!==item.completedAt || Date.parse(turn.completedAt)>Date.parse(cutoff)) continue;
            const evidence = this.evidence(scope.agentType,sessionId,turn,cutoff,includeExpired);
            if (evidence.invalid || !evidence.records.length) continue;
            if (typeof item.digest === 'string') {
                if (evidence.digest !== item.digest) continue;
            } else {
                const remaining = item.digest.filter(([origin,id]) => !this.store.isExpiredSource(scope.agentType,origin,id));
                if (!isDeepStrictEqual(remaining,evidence.local)) continue;
            }
            accepted.set(item.turnKey,{turn,evidence});
        }
        if (native.snapshots.length) {
            const byTurn = new Map<string,CodexSnapshot[]>();
            for (const snapshot of native.snapshots) for (const turn of snapshot.turns) {
                if (!accepted.has(turn.rootTurnId)) continue;
                const group = byTurn.get(turn.rootTurnId) ?? [];
                group.push({...snapshot,sourcePath:'auto-history:'+JSON.stringify([snapshot.sourcePath,turn.rootTurnId]),turns:[turn]});
                byTurn.set(turn.rootTurnId,group);
            }
            // Parent/child executions of a round commit together; release the writer between bounded groups.
            let chunk: CodexSnapshot[] = [];
            for (const group of byTurn.values()) {
                chunk = chunk.concat(group);
                if (chunk.length < 32) continue;
                assertActive?.();
                this.store.codex.apply(chunk,{historical:true,requireBinding:true});
                chunk = [];
                await new Promise<void>(resolve=>setImmediate(resolve));
                this.active(scopeId,scope);
            }
            if (chunk.length) {
                assertActive?.();
                this.store.codex.apply(chunk,{historical:true,requireBinding:true});
            }
        }
        let skipped = selected.length-accepted.size;
        for (const [index, {turn,evidence}] of [...accepted.values()].entries()) {
            if (index%32===0) { await new Promise<void>(resolve=>setImmediate(resolve)); assertActive?.(); this.active(scopeId,scope); }
            if (turn.source) {
                assertActive?.();
                const allowed = new Set(evidence.records.map(record=>JSON.stringify(record)));
                this.store.db.exec('BEGIN');
                try {
                    if (!this.importTurns(scope,turn.source,[turn],allowed)) {
                        this.store.db.exec('ROLLBACK'); skipped++; continue;
                    }
                    this.store.db.exec('COMMIT');
                    evidence.records = evidence.records.filter(record => evidence.expired.has(record.sourceId) || allowed.has(JSON.stringify(record)));
                }
                catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
            }
            // Only a revalidated native turn may supply expired content. Keep it out of traces and checkpoints.
            if (evidence.expired.size) {
                const owner = this.store.row(`SELECT u.id FROM turns u JOIN sessions s ON s.id=u.sessionId
                    WHERE coalesce(u.scopeId,s.objectId)=? AND s.nativeSessionId=? AND u.nativeKey=turn_key(?)`,scopeId,sessionId,turn.key);
                if (!owner) { skipped++; continue; }
                for (const record of evidence.records) {
                    const input = evidence.expired.get(record.sourceId);
                    if (!input) continue;
                    const replay = stripImages(normalizeTaskTrace(scope.agentType,input));
                    if (!replay?.message || !hasTaskContent(replay.message)) continue;
                    const {message:_duplicate,...raw} = object(replay.raw);
                    record.replay = {...replay,raw,conversationId:String(owner.id)};
                }
            }
            if (!turn.localId && scope.agentType === 'codex-cli') {
                const round = this.store.row(`SELECT r.conversationId FROM codex_rounds r JOIN sessions s ON s.id=r.ownerSessionId
                    WHERE s.objectId=? AND s.nativeSessionId=? AND r.rootTurnId=? AND r.captureStatus='complete'`,scopeId,sessionId,turn.key);
                const current = round && this.storedTurn(scope,sessionId,String(round.conversationId));
                if (!current) { skipped++; continue; }
                const ordered = this.evidence(scope.agentType,sessionId,current,cutoff);
                const originals = new Map(turn.records.map(record=>[record.sourceId,record.message?.chat_time]));
                const ids = new Set(evidence.records.filter(record=>!this.store.isExpiredSource(scope.agentType,record.nativeSessionId,record.sourceId)).map(record=>record.sourceId));
                if (ordered.invalid || ordered.records.length!==ids.size || ordered.records.some(record=>!ids.has(record.sourceId))
                    || current.records.some(record=>ids.has(record.sourceId) && record.message?.chat_time !== originals.get(record.sourceId))) { skipped++; continue; }
                if (evidence.expired.size) {
                    const byId = new Map(evidence.records.map(record=>[record.sourceId,record]));
                    const merged = this.store.codex.orderedRoundRecords(String(round!.conversationId),turn.records
                        .filter(input=>byId.has(input.sourceId) && input.message)
                        .map(input=>({...input,rootTurnId:turn.key,message:input.message!})));
                    for (const row of merged) records.push(byId.get(String(row.sourceId))!);
                } else for (const record of ordered.records) records.push(record);
            } else if (turn.localId && scope.agentType !== 'codex-cli') {
                // Validate the original manifest before applying presentation order to local records.
                const byId = new Map(evidence.records.map(record => [record.sourceId,record]));
                for (const row of orderTurnTraces(turn.records)) {
                    const record = byId.get(row.sourceId);
                    if (record) records.push(record);
                }
            } else for (const record of evidence.records) records.push(record);
        }
        return {records:records.filter(record=>record.replay || !this.store.isExpiredSource(scope.agentType,record.nativeSessionId,record.sourceId)),skipped};
    }
    private importTurns(scope: MemoryScope, source: Source, turns: HistoricalTurn[], allowed: Set<string>) {
        const known = this.store.row('SELECT id FROM sessions WHERE agentType=? AND nativeSessionId=?',scope.agentType,source.nativeSessionId);
        const session = known ? this.store.session(String(known.id))!
            : this.store.registerSession({ agentType: scope.agentType, nativeSessionId: source.nativeSessionId, cwd: source.cwd });
        if (source.doubao && (session.objectId !== scope.id || !this.store.memory.ownsDirectory(session,scope))) throw new Error('豆包工作会话已关联其他项目，历史读取已停止');
        let consistent = true;
        const touched = new Set<string>();
        for (const item of turns) {
            this.store.requireCaptureSpace();
            const records = item.records.filter(record => {
                if (!this.store.isExpiredRecord(scope.agentType,source.nativeSessionId,record)) return true;
                allowed.delete(JSON.stringify({nativeSessionId:source.nativeSessionId,sourceId:record.sourceId}));
                return false;
            });
            if (!records.some(record => !isTraceControl(record) && allowed.has(JSON.stringify({nativeSessionId:source.nativeSessionId,sourceId:record.sourceId})))) continue;
            const existing = records.map(record => this.store.row('SELECT id,conversationId,raw,message FROM traces WHERE sessionId=? AND sourceId=source_key(?)', session.id, record.sourceId));
            if (scope.agentType==='workbuddy' && this.store.workBuddyConflicts(session.id,records).size) return false;
            if (source.doubao) this.checkStoredDoubao(session.id, item);
            const conversations = new Set(existing.flatMap(record => record?.conversationId ? [String(record.conversationId)] : []));
            const knownTurn = conversations.size === 1 ? this.store.row('SELECT id FROM turns WHERE id=?', [...conversations][0]!) : undefined;
            const key = knownTurn ?? this.store.row('SELECT id FROM turns WHERE sessionId=? AND nativeKey=turn_key(?)',session.id,item.key);
            if (key && this.store.session(session.id,String(key.id))?.objectId !== scope.id) return false;
            const turn = key ?? this.store.startTurn(session.id,item.key,false,scope.id);
            for (const [index, input] of records.entries()) {
                if (!isTraceControl(input) && !allowed.has(JSON.stringify({ nativeSessionId: source.nativeSessionId, sourceId: input.sourceId }))) continue;
                const record = isTraceControl(input) ? input : stripImages(normalizeTaskTrace(scope.agentType, input));
                if (!record?.message || !isTraceControl(record) && !hasTaskContent(record.message)) continue;
                if (Array.isArray(object(input.raw).bindCallIds)) record.raw = { ...object(record.raw), bindCallIds: object(input.raw).bindCallIds };
                if (existing[index] && this.store.restoreTrace(Number(existing[index]!.id), record)) {
                    touched.add(String(existing[index]!.conversationId));
                    continue;
                }
                if (scope.agentType === 'workbuddy' && this.store.mergeWorkBuddyTrace(session, record, touched)) {
                    const merged = this.store.row("SELECT json_extract(message,'$.chat_time') AS time FROM traces WHERE sessionId=? AND sourceId=source_key(?)", session.id, input.sourceId);
                    if (record.message.chat_time && merged?.time !== record.message.chat_time) consistent = false;
                    continue;
                }
                if (existing[index] && record.message.chat_time !== JSON.parse(String(existing[index]!.message)).chat_time) consistent = false;
                const inserted = this.store.db.prepare('INSERT OR IGNORE INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)')
                    .run(session.id, String(turn.id), this.store.sourceKey(record.sourceId), encodeTraceRaw(record.raw, record.message), JSON.stringify(record.message), new Date().toISOString());
                if (inserted.changes) touched.add(String(turn.id));
            }
            this.store.db.prepare('UPDATE turns SET completedAt=COALESCE(completedAt,?) WHERE id=?').run(item.completedAt, String(turn.id));
            if (this.store.row("SELECT 1 FROM local_turn_state WHERE conversationId=? AND captureStatus='incomplete'",String(turn.id)))
                this.store.updateCaptureState(session,String(turn.id));
        }
        if (scope.agentType === 'workbuddy') this.store.refreshUnsentBatches(session.id, touched);
        return consistent;
    }
    private checkStoredDoubao(sessionId: string, turn: HistoricalTurn) {
        const stored = this.store.rows('SELECT t.sourceId,t.message FROM traces t JOIN turns u ON u.id=t.conversationId WHERE t.sessionId=? AND u.nativeKey=turn_key(?)', sessionId, turn.key);
        const rows = new Map(turn.records.map(input => {
            const record = isTraceControl(input) ? input : stripImages(normalizeTaskTrace('doubao-work', input));
            return [input.sourceId, JSON.stringify(record?.message)];
        }));
        if (stored.some(row => rows.get(String(row.sourceId)) !== row.message)
            || turn.records.some(record => this.store.row('SELECT 1 FROM traces t LEFT JOIN turns u ON u.id=t.conversationId WHERE t.sessionId=? AND t.sourceId=source_key(?) AND u.nativeKey IS NOT turn_key(?)', sessionId, record.sourceId, turn.key)))
            throw new Error('豆包工作历史轨迹与已有本地记录冲突');
    }
    private async *sourceGroups(scope: MemoryScope, assertActive?: () => void) {
        const rows = this.store.rows(`SELECT s.id,s.nativeSessionId,t.id AS turnId,t.completedAt AS latestCompletedAt FROM sessions s
            JOIN turns t ON t.sessionId=s.id WHERE coalesce(t.scopeId,s.objectId)=?
            AND t.completedAt IS NOT NULL ORDER BY julianday(t.completedAt) DESC`,scope.id);
        const local = new Map<string,typeof rows[number]>();
        for (const row of rows) {
            const id = String(row.nativeSessionId);
            if (!local.has(id) && (sidebarAgent(scope.agentType)
                ? this.store.memory.resolve(scope.agentType,scope.root,true,id)?.id === scope.id
                : this.store.memory.ownsDirectory(this.store.session(String(row.id),String(row.turnId))!,scope)))
                local.set(id, row);
        }
        const localRows=[...local.values()];
        const groups = new Map<string,Source[]>();
        const describe = (sessionId: string, sources: Source[]) => {
            const row=local.get(sessionId), bounds=sources.map(source=>source.latestCompletedAt);
            if(row)bounds.push(String(row.latestCompletedAt));
            const latestCompletedAt=bounds.length && bounds.every(time=>typeof time==='string' && Number.isFinite(Date.parse(time)))
                ? (bounds as string[]).sort((a,b)=>Date.parse(a)-Date.parse(b)).at(-1) : undefined;
            return {sessionId,sources,localId:row?String(row.id):undefined,latestCompletedAt};
        };
        if(this.nativeHistoryAvailable(scope.agentType)) {
            const iterator=this.sources(scope)[Symbol.asyncIterator]();
            try {
                while(true) {
                    assertActive?.(); this.active(scope.id,scope);
                    const next=await iterator.next(); if(next.done)break;
                    const source=next.value, group=groups.get(source.nativeSessionId)??[];
                    if(group.some(prior=>prior.path===source.path))continue;
                    group.push(source);groups.set(source.nativeSessionId,group);
                    if(scope.agentType!=='codex-cli')yield describe(source.nativeSessionId,group);
                }
            } finally {await iterator.return?.(undefined);}
        }
        if(scope.agentType==='codex-cli') {
            const byId=new Map([...groups.values()].flat().map(source=>[source.nativeSessionId,source]));
            const owners=new Map<string,Source[]>();
            for(const source of byId.values()) {
                const seen=new Set<string>();let id=source.nativeSessionId;
                while(byId.get(id)?.parentNativeSessionId&&!seen.has(id)){seen.add(id);id=byId.get(id)!.parentNativeSessionId!;}
                const group=owners.get(id)??[];group.push(source);owners.set(id,group);
            }
            groups.clear();
            for(const [id,group] of [...owners].sort((a,b)=>Math.max(...b[1].map(s=>s.modifiedAt??0))-Math.max(...a[1].map(s=>s.modifiedAt??0)))) {
                groups.set(id,group);yield describe(id,group);
            }
        }
        for(const row of localRows) {
            const id=String(row.nativeSessionId);if(!groups.has(id))yield describe(id,[]);
        }
    }
    private async *sources(scope: MemoryScope): AsyncGenerator<Source> {
        const adapter = integrations.get(scope.agentType);
        if (adapter) return yield* adapter.sources(scope.root, this.options.home);
        if (scope.agentType === 'doubao-work') {
            if (!await adapterInstalled(doubaoProfile, {home: this.options.home})) throw new Error('豆包工作接入尚未安装');
            this.active(scope.id, scope);
            this.doubao ??= new DoubaoHost(this.options.home);
            await this.doubao.refresh();
            this.active(scope.id, scope);
            const sessions = new Map<string, Source>();
            for (const turn of this.doubao.completed()) {
                if (!this.store.sessionDirectoryMatches(scope,turn.root) || this.store.memory.resolve('doubao-work', turn.root)?.id !== scope.id) continue;
                const known = this.store.row('SELECT cwd,objectId FROM sessions WHERE agentType=? AND nativeSessionId=?', 'doubao-work', turn.sessionId);
                if (known && (known.objectId !== scope.id || !this.store.memory.ownsDirectory({objectId:scope.id,nativeSessionId:turn.sessionId,cwd:String(known.cwd)},scope))) continue;
                let source = sessions.get(turn.sessionId);
                if (!source) {
                    source = {path:join(doubaoSessionsPath(this.options.home),turn.sessionId), cwd:turn.root, nativeSessionId:turn.sessionId, doubao:[]};
                    sessions.set(turn.sessionId, source);
                }
                source.doubao!.push(turn);
            }
            yield* [...sessions.values()].map(source=>({...source,modifiedAt:Math.max(...source.doubao!.map(turn=>turn.endedAt)),
                latestCompletedAt:new Date(Math.max(...source.doubao!.map(turn=>turn.endedAt))).toISOString()}))
                .sort((a,b)=>b.modifiedAt-a.modifiedAt); return;
        }
        if (scope.agentType === 'prime-agent') {
            const sources=(await primeSources(this.options.home)).filter(source=>this.store.sessionDirectoryMatches(scope,source.cwd));
            yield* await this.byModification(sources);
            return;
        }
        const home = this.options.home ?? homedir();
        const base = (variable: string, fallback: string) => this.options.home ? join(home, fallback) : process.env[variable] || join(home, fallback);
        if (scope.agentType === 'codex-cli') {
            const roots = this.options.codexRoots ?? [join(base('CODEX_HOME', '.codex'), 'sessions')];
            const headers = [];
            for (const root of roots) for (const path of await sourceFiles(root)) {
                const header = await sourceHeader(path); if (header) headers.push(header);
            }
            const selected = new Set(headers.filter(header => header.sourceKind === 'user' && this.store.memory.resolve(scope.agentType, header.cwd, true, header.id)?.id === scope.id).map(header => header.id));
            let prior = -1;
            while (prior !== selected.size) { prior = selected.size; for (const header of headers) if (header.sourceKind === 'subagent' && header.parent && selected.has(header.parent)) selected.add(header.id); }
            yield* await this.byModification(headers.filter(header=>selected.has(header.id)).map(header=>({
                path:header.path,nativeSessionId:header.id,cwd:header.cwd,parentNativeSessionId:header.parent,
            })));
            return;
        }
        yield* this.fileSources(scope.agentType,cwd => {
            try { return this.store.memory.resolve(scope.agentType,cwd)?.id === scope.id; }
            catch (error) { if (error instanceof DirectoryConflict) return false; throw error; }
        });
    }
    // Coalesce Stop/SessionEnd on the existing capture tick. A later append or a
    // restart is still covered by the normal fingerprint-based gap scan.
    private workBuddyGaps = new Map<string,Source & {start:string}>();
    queueWorkBuddy(sessionId: string, path: string) {
        const session = this.store.session(sessionId), start = this.store.memory.captureStart('workbuddy');
        if (!start || session?.agentType !== 'workbuddy' || !this.store.row(`SELECT 1 FROM turns u JOIN local_turn_state l ON l.conversationId=u.id
            WHERE u.sessionId=? AND l.captureStatus='incomplete' AND l.outcome IS NULL LIMIT 1`,sessionId)) return;
        this.workBuddyGaps.set(sessionId,{path,nativeSessionId:session.nativeSessionId,cwd:session.cwd,start});
    }
    async flushWorkBuddy() {
        if (!this.workBuddyGaps.size) return;
        const sources = [...this.workBuddyGaps.values()];
        this.workBuddyGaps.clear();
        await this.recoverNative(true,{agentType:'workbuddy',sources});
    }
    // One best-effort check per submission. Overflow and long turns still have the regular gap scan.
    private kimiChecks: { sessionId:string; nativeSessionId:string; key:string; due:number }[] = [];
    queueKimi(sessionId:string, nativeSessionId:string, key:string) {
        if (this.kimiChecks.length < 64) this.kimiChecks.push({sessionId,nativeSessionId,key,due:Date.now()+5_000});
    }
    get kimiDue() { return (this.kimiChecks[0]?.due ?? Infinity) <= Date.now(); }
    async flushKimi() {
        const turns = new Map<string,Set<string>>();
        while (this.kimiDue && turns.size < 4) {
            const {sessionId,nativeSessionId,key} = this.kimiChecks.shift()!;
            if (!this.store.row(`SELECT 1 FROM turns u LEFT JOIN local_turn_state l ON l.conversationId=u.id
                WHERE u.sessionId=? AND u.nativeKey=turn_key(?) AND l.outcome IS NULL
                  AND (u.completedAt IS NULL OR l.captureStatus='incomplete')`,sessionId,key)) continue;
            const keys = turns.get(nativeSessionId) ?? new Set<string>();
            turns.set(nativeSessionId,keys.add(key));
        }
        if (turns.size) await this.recoverNative(true,{agentType:'kimi-code',turns});
    }
    private async *kimiGapSources(turns:Map<string,Set<string>>) {
        const index = await this.kimiSources();
        for (const id of turns.keys()) {
            const source = index.get(id);
            if (source && isAbsolute(source.cwd)) yield source;
        }
    }
    // Service startup and interrupted captures share the native history readers.
    // No binding, history job, recall request or automatic creation is involved.
    async recoverNative(onlyGaps=false, target?: RecoveryTarget) {
        const kimiTurns = target?.agentType==='kimi-code' ? target.turns : undefined;
        const workBuddySources = target?.agentType==='workbuddy' ? target.sources : undefined;
        for (const agentType of target ? [target.agentType] : fileAgents) {
            if (this.closed) return;
            const start = this.store.memory.captureStart(agentType);
            if (!start) continue;
            const adapter = integrations.get(agentType);
            const gaps = !kimiTurns && !adapter && onlyGaps && new Set(this.store.rows(`SELECT DISTINCT s.nativeSessionId FROM sessions s
                JOIN turns u ON u.sessionId=s.id LEFT JOIN local_turn_state l ON l.conversationId=u.id
                WHERE s.agentType=? AND l.outcome IS NULL AND (l.captureStatus='incomplete'
                    OR (s.agentType='kimi-code' AND u.completedAt IS NULL))`,
                agentType).map(row=>String(row.nativeSessionId)));
            if (gaps && !gaps.size) continue;
            const check = () => {
                if (this.closed || this.store.memory.captureStart(agentType)!==start) throw new Error('CAPTURE_INSTALLATION_CHANGED');
            };
            try {
                const sources: AsyncIterable<Source> | Source[] = kimiTurns ? this.kimiGapSources(kimiTurns)
                    : workBuddySources?.filter(source=>source.start===start)
                    ?? adapter?.sources(undefined, this.options.home) ?? this.fileSources(agentType,isAbsolute,Date.parse(start));
                for await (const source of sources) {
                    check();
                    if (gaps && !gaps.has(source.nativeSessionId)) continue;
                    const fingerprint = async () => {
                        let activityAt = 0;
                        const revision = async (path:string) => {
                            const info = await stat(path,{bigint:true});
                            activityAt = Math.max(activityAt,Number(info.mtimeMs));
                            return [info.dev,info.ino,info.size,info.mtimeNs].join(':');
                        };
                        return { revision:start + ':' + (source.readerIdentity ? source.readerIdentity + ':' : '') + await revision(source.path) + (agentType.startsWith('opencode-')
                            ? ':' + await revision(source.path+'-wal').catch(()=>'-') : ''), activityAt:new Date(activityAt).toISOString() };
                    };
                    const key = createHash('sha256').update(JSON.stringify([source.path,source.nativeSessionId,source.cwd])).digest('hex');
                    try {
                        const {revision:before,activityAt} = await fingerprint();
                        check();
                        if (this.store.row('SELECT revision FROM native_checkpoints WHERE agentType=? AND source=?',agentType,key)?.revision===before) continue;
                        const scope = this.store.memory.local(agentType,source.cwd,false);
                        if (!scope || workBuddySources && !await this.sameSource(scope,source)) continue;
                        const turns: HistoricalTurn[] = [];
                        const cutoff = new Date().toISOString();
                        const native = adapter ? adapter.history(source,cutoff,this.options.home)
                            : agentType==='workbuddy' ? this.workBuddyTurns(source,check) : this.fileTurns(scope,source,cutoff,check);
                        let deferred = false;
                        for await (const turn of native) {
                            if (agentType==='workbuddy' && turn.completedAt>cutoff) { deferred=true; continue; }
                            if (turn.completedAt>=start && (!kimiTurns || kimiTurns.get(source.nativeSessionId)?.has(turn.key))) turns.push(turn);
                        }
                        if ((await fingerprint()).revision!==before) continue;
                        if (source.readerIdentity && !ownsOpenCodeSource(agentType,this.options,source)) continue;
                        check();
                        for (const turn of turns) restoreNativeTurn(this.store,{agentType,...source},turn,start);
                        // An unchanged JSONL can become eligible when the host clock catches up.
                        // A targeted read cannot checkpoint unrelated turns in this file.
                        if (kimiTurns || deferred || activityAt<sourceCutoff()) continue;
                        this.store.db.prepare('INSERT OR REPLACE INTO native_checkpoints(agentType,source,revision,activityAt) VALUES(?,?,?,?)').run(agentType,key,before,activityAt);
                    } catch (error) {
                        check();
                        if (object(error).code!=='ENOENT') this.store.diagnostic('Native capture '+agentType+': '+String(error));
                    }
                }
            } catch (error) { if (!this.closed) this.store.diagnostic('Native discovery '+agentType+': '+String(error)); }
        }
    }

    private async *fileSources(agentType: string, matches: (cwd: string)=>boolean, since = 0): AsyncGenerator<Source> {
        const home = this.options.home ?? homedir();
        const base = (variable: string, fallback: string) => this.options.home ? join(home, fallback) : process.env[variable] || join(home, fallback);
        if (agentType.startsWith('opencode-')) {
            yield* openCodeSources(agentType,this.options,matches);
            return;
        }
        if (agentType === 'kimi-code') {
            const sources=[...(await this.kimiSources()).values()].filter(source=>matches(source.cwd));
            yield* await this.byModification(sources);
            return;
        }
        const root = agentType === 'deepseek-harness'  ? join(base('DSH_HOME', '.dsh'), 'sessions')
            : agentType === 'pi' ? join(base('PI_CODING_AGENT_DIR', '.pi/agent'), 'sessions')
            : agentType === 'claude-code' ? join(base('CLAUDE_CONFIG_DIR', '.claude'), 'projects')
            : agentType === 'workbuddy' ? join(await workbuddyConfigDir(this.options.home), 'projects') : undefined;
        if (!root) throw new Error(`${agentType} 暂无可验证的本地历史读取器，不能上传历史会话`);
        let paths = await this.files(root, agentType === 'deepseek-harness' ? 2 : 1);
        if (agentType === 'deepseek-harness') {
            paths = paths.filter(path => /\/session(?:\.v\d+)?\.jsonl(?:\.zstd)?$/.test(path));
            paths.sort((a, b) => Number(/\.v(\d+)/.exec(b)?.[1] ?? 0) - Number(/\.v(\d+)/.exec(a)?.[1] ?? 0) || Number(b.endsWith('.zstd')) - Number(a.endsWith('.zstd')));
            paths = [...new Map(paths.reverse().map(path => [dirname(path), path])).values()];
        }
        for (const {path,modifiedAt} of await this.byModification(paths.map(path=>({path})))) {
            if (modifiedAt < since && !path.endsWith('.meta.json')) continue;
            if (path.endsWith('.meta.json')) {
                const metadata = object(JSON.parse(await readFile(path, 'utf8'))), cwd = textField(metadata, 'cwd');
                const nativeSessionId = textField(metadata, 'sessionId', 'session_id', 'id') ?? basename(path, '.meta.json');
                if (cwd && matches(cwd)) yield {path:path.replace(/\.meta\.json$/,'.jsonl'),nativeSessionId,cwd:resolve(cwd),modifiedAt};
                continue;
            }
            const lines = (await this.header(path)).split('\n');
            for (const line of lines) {
                if (!line.trim()) continue;
                let row; try { row = object(JSON.parse(line)); } catch { continue; }
                const cwd = textField(row, 'cwd');
                if (!cwd) continue;
                const nativeSessionId = textField(row, 'sessionId', 'session_id', 'id');
                if (nativeSessionId && matches(cwd)) yield {path,nativeSessionId,cwd:resolve(cwd),startedAt:isoTime(row.timestamp??row.createdAt),modifiedAt};
                break;
            }
        }

    }
    /** The Kimi index is authoritative for cwd. Share a verified revision across sessions and invalidate on replacement. */
    private async kimiSources() {
        const root = this.options.home ? join(this.options.home,'.kimi-code') : process.env.KIMI_CODE_HOME || join(homedir(),'.kimi-code');
        let file;
        try { file = await open(join(root,'session_index.jsonl'),'r'); }
        catch (error) { if (object(error).code !== 'ENOENT') throw error; this.kimiIndex = undefined; return new Map<string,Source>(); }
        const revision = async () => {
            const stat = await file.stat({bigint:true});
            return [stat.dev,stat.ino,stat.size,stat.ctimeNs,stat.mtimeNs].join(':');
        };
        try {
            const before = await revision();
            if (this.kimiIndex?.revision === before) return this.kimiIndex.sessions;
            const sessions = new Map<string,Source>();
            for (const line of (await file.readFile('utf8')).split('\n')) {
                let item; try { item = object(JSON.parse(line)); } catch { continue; }
                const nativeSessionId = textField(item,'sessionId'), cwd = textField(item,'workDir'), directory = textField(item,'sessionDir');
                if (!nativeSessionId) continue;
                sessions.delete(nativeSessionId);
                if (cwd && directory && resolve(directory).startsWith(resolve(root,'sessions') + sep) && basename(directory) === nativeSessionId)
                    sessions.set(nativeSessionId,{nativeSessionId,cwd,path:join(directory,'agents','main','wire.jsonl')});
            }
            if (before !== await revision()) throw new Error('Kimi 会话索引读取期间发生变化');
            this.kimiIndex = {revision:before,sessions};
            return sessions;
        } finally { await file.close(); }
    }
    private async codex(scan: { sources: Source[]; cutoff: string }, scope: MemoryScope): Promise<CodexSnapshot[]> {
        const snapshots: CodexSnapshot[] = [];
        for (const source of scan.sources) {
            this.active(scope.id, scope);
            const { snapshot } = await readCodexRollout(source.path);
            source.startedAt = snapshot.startedAt ?? snapshot.turns.map(turn => turn.startedAt).filter((time): time is string => typeof time === 'string').sort()[0];
            if (snapshot.parentNativeSessionId !== source.parentNativeSessionId || snapshot.nativeSessionId !== source.nativeSessionId || snapshot.cwd !== source.cwd) throw new Error('历史会话源身份已变化，历史读取已停止');
            for (const turn of snapshot.turns) turn.records = filterBindRecords(turn.records);
            snapshots.push(snapshot);
        }
        const byId = new Map(snapshots.map(snapshot => [snapshot.nativeSessionId, snapshot]));
        const owner = (snapshot: CodexSnapshot) => {
            const seen = new Set<string>();
            let source: CodexSnapshot | undefined = snapshot;
            while (source && !seen.has(source.nativeSessionId)) {
                seen.add(source.nativeSessionId);
                if (source.sourceKind === 'user') return source.nativeSessionId;
                source = source.parentNativeSessionId ? byId.get(source.parentNativeSessionId) : undefined;
            }
            return undefined;
        };
        const groups = new Map<string, { snapshot: CodexSnapshot; turn: CodexSnapshot['turns'][number] }[]>();
        for (const snapshot of snapshots) for (const turn of snapshot.turns) {
            const root = owner(snapshot); if (!root) continue;
            const key = JSON.stringify([root, turn.rootTurnId]), group = groups.get(key) ?? [];
            group.push({ snapshot, turn }); groups.set(key, group);
        }
        const complete = new Set<CodexSnapshot['turns'][number]>();
        for (const group of groups.values()) {
            if (!group.some(item => item.snapshot.sourceKind === 'user' && item.turn.records.some(record => record.message.role === 'user'))) continue;
            if (!group.some(item => item.snapshot.sourceKind==='user' && item.turn.records.some(record=>isAnswer(record.message)))) continue;
            if (group.some(item => item.turn.status !== 'completed' || !item.turn.completedAt || item.turn.completedAt > scan.cutoff! || item.turn.gaps.length || item.snapshot.gaps.length)) continue;
            if (group.some(item => item.turn.expectedChildren.some(child => child.status !== 'failed' && !group.some(candidate => candidate.snapshot.nativeSessionId !== item.snapshot.nativeSessionId && matchesCodexChild(child, candidate.snapshot, candidate.turn.startedAt))))) continue;
            for (const item of group) complete.add(item.turn);
        }
        return snapshots.map(snapshot => ({ ...snapshot, turns: snapshot.turns.filter(turn => complete.has(turn)) })).filter(snapshot => snapshot.turns.length);
    }
    private async *groupTurns(scope: MemoryScope, sources: Source[], cutoff: string, assertActive?: () => void) {
        for(const source of sources)yield* this.turns(scope,source,cutoff,assertActive);
    }
    private async *turns(scope: MemoryScope, source: Source, cutoff: string, assertActive?: () => void): AsyncGenerator<HistoricalTurn> {
        for await(const turn of this.sourceTurns(scope,source,cutoff,assertActive))yield {...turn,records:filterBindRecords(turn.records.map(record=>({...record,nativeTurnId:record.nativeTurnId??turn.key})))};
    }
    private async *sourceTurns(scope: MemoryScope, source: Source, cutoff: string, assertActive?: () => void): AsyncGenerator<HistoricalTurn> {
        this.active(scope.id, scope);
        const adapter = integrations.get(scope.agentType);
        if (adapter) return yield* adapter.history(source, cutoff, this.options.home);
        if (source.doubao) {
            for (const turn of source.doubao) {
                if (turn.endedAt > Date.parse(cutoff)) continue;
                this.active(scope.id, scope);
                const records = await readDoubaoTurn(turn, this.options.home);
                if (records?.length) yield {key:turn.questionId,records,completedAt:new Date(turn.endedAt).toISOString()};
            }
            return;
        }
        if (scope.agentType === 'prime-agent') {
            const before = await stat(source.path);
            const snapshot = await readPrimeSession(source.path);
            if (snapshot.nativeSessionId !== source.nativeSessionId || snapshot.cwd !== source.cwd) throw new Error('Prime 历史会话身份发生变化');
            if (snapshot.partial || !primeIdle(snapshot, await primeStatus(this.options.home))) return [];
            const after = await stat(source.path);
            if (before.dev !== after.dev || before.ino !== after.ino || before.size !== after.size || before.mtimeMs !== after.mtimeMs)
                throw new Error('Prime 历史会话读取期间发生变化，历史读取已停止');
            yield* snapshot.turns.filter((turn): turn is HistoricalTurn => !!turn.completedAt && turn.completedAt <= cutoff
                && turn.records.every(record => typeof record.message?.chat_time === 'string' && record.message.chat_time <= cutoff));
            return;
        }
        yield* this.fileTurns(scope,source,cutoff,()=>{ assertActive?.(); this.active(scope.id,scope); });
    }
    private async *workBuddyTurns(source: Source, check: ()=>void, cutoff?: string): AsyncGenerator<HistoricalTurn> {
        const reader = new WorkBuddyTranscript(source.nativeSessionId);
        let count = 0;
        for await (const input of transcriptRows(transcriptLines(source.path),'workbuddy:'+source.nativeSessionId)) {
            if (++count%64===0) { await new Promise<void>(resolve=>setImmediate(resolve)); check(); }
            if (cutoff && (workbuddyTime(object(input.raw)) ?? '')>cutoff) continue;
            reader.add(input);
        }
        for (const turn of reader.turns()) if (turn.completedAt) yield {...turn,completedAt:turn.completedAt};
    }
    private async *fileTurns(scope: Pick<MemoryScope,'agentType'|'id'>, source: Source, cutoff: string, check: ()=>void): AsyncGenerator<HistoricalTurn> {
        if (scope.agentType.startsWith('opencode-')) {yield* this.openCodeTurns(scope,source,cutoff);return;}
        if (scope.agentType==='workbuddy') {yield* this.workBuddyTurns(source,check,cutoff);return;}
        if (scope.agentType==='kimi-code') {
            const reader = new KimiTranscript();
            let count = 0;
            for await (const input of transcriptRows(transcriptLines(source.path),'kimi-code:'+source.nativeSessionId)) {
                if (++count%64===0) { await new Promise<void>(resolve=>setImmediate(resolve)); check(); }
                if ((kimiTime(object(input.raw)) ?? '')<=cutoff) reader.add(input);
            }
            for (const turn of reader.turns()) if (turn.completedAt) yield {...turn,completedAt:turn.completedAt};
            return;
        }
        const rows = scope.agentType==='claude-code'
            ? transcriptRows(transcriptLines(source.path),`${scope.agentType}:${source.nativeSessionId}`)
            : this.nativeRows(scope.agentType,source.path);
        let records: TraceInput[] = [], key = '', completedAt: string | undefined, missingCompletionTime = false, outcome: HistoricalTurn['outcome'];
        const finish = (): HistoricalTurn | undefined => {
            const turn = key && records.length && completedAt ? {key,records,completedAt,outcome,...(missingCompletionTime?{missingCompletionTime}:{})} : undefined;
            outcome=undefined;missingCompletionTime=false;records=[];key='';completedAt=undefined;return turn;
        };
        const claudeInternal = scope.agentType === 'claude-code' ? createClaudeCompactionFilter() : undefined;
        let rowCount=0;
        for await (const input of rows) {
            if(++rowCount%64===0) {await new Promise<void>(resolve=>setImmediate(resolve));check();}
            const raw=object(input.raw);
            const time=historyTimes[scope.agentType]?.(raw);
            if (time && time > cutoff) continue;
            // Internal stop/status fields must not complete, fail or split a real turn.
            if (claudeInternal ? claudeInternal(raw) : isInternalTranscriptRecord(scope.agentType,raw)) continue;
            const record=normalizeTaskTrace(scope.agentType,input);
            if(record?.message) {
                const {chat_time:_inferred,...body}=record.message;
                record.message={...body,...(time?{chat_time:time}:{})};
                record.raw={...object(record.raw),message:record.message};
            }
            if (record?.message?.role === 'user') {
                const turn=finish();if(turn)yield turn;
                key = record.nativeTurnId ?? textField(object(raw.data), 'id') ?? textField(raw, 'uuid', 'id') ?? record.sourceId;
            }
            if (record && key) { records.push(record); completedAt = undefined; }
            if (['function_call', 'function_call_result', 'tool.call.started', 'tool.result'].includes(String(raw.type))) completedAt = undefined;
            const stop = object(raw.message).stop_reason ?? object(raw.message).stopReason;
            if (stop==='error' || raw.status==='failed') outcome='failed';
            else if (stop==='aborted' || raw.status==='cancelled') outcome='cancelled';
            else if (raw.status==='interrupted') outcome='interrupted';
            if (['turn/end', 'turn.end', 'turn.completed', 'turn.finished'].includes(String(raw.type)) || ['end_turn', 'stop', 'error', 'aborted'].includes(String(stop))) { completedAt = time ?? cutoff; missingCompletionTime = !time; }
        }
        const turn=finish();if(turn)yield turn;
    }
    private *openCodeTurns(scope: Pick<MemoryScope,'agentType'|'id'>, source: Source, cutoff: string): Generator<HistoricalTurn> {
        const opened = openCodeSource(scope.agentType,this.options,source);
        if (!opened) return;
        const {db,schema,reader} = opened;
        try {
            const legacyId = (id:string) => {
                const row = this.store.row(`SELECT t.sourceId FROM traces t JOIN sessions s ON s.id=t.sessionId
                    LEFT JOIN turns u ON u.id=t.conversationId
                    WHERE s.agentType=? AND coalesce(u.scopeId,s.objectId)=? AND s.nativeSessionId=?
                      AND (json_extract(t.raw,'$.data.message.id')=? OR json_extract(t.raw,'$.info.id')=?) LIMIT 1`,
                    scope.agentType, scope.id, source.nativeSessionId, id, id);
                return row ? String(row.sourceId) : undefined;
            };
            yield* reader.turns(db,schema,source.nativeSessionId,cutoff,legacyId);
        } finally {db.close();}
    }
    private async *nativeRows(agentType: string, path: string): AsyncGenerator<TraceInput> {
        let index=0;
        for await(const line of transcriptLines(path)) {
            if(!line)continue;
            const ordinal=index++;
            try {
                const raw=sourceRow(object(JSON.parse(line)));
                yield {raw,sourceId:agentType==='pi'?`entry:${raw.id}`:`event:${raw.seq??ordinal}`};
            } catch { /* An incomplete source row cannot become a task message. */ }
        }
    }
    private async header(path: string): Promise<string> {
        let header='';
        for await(const line of transcriptLines(path)) {
            header+=line+'\n';
            try {if(textField(object(JSON.parse(line)),'cwd'))return header;} catch {}
            if(header.length>65536)return header;
        }
        return header;
    }
    private async byModification<T extends {path:string}>(sources: T[]) {
        const files: (T & {modifiedAt:number})[] = [];
        for(const source of sources) {
            try {files.push({...source,modifiedAt:(await stat(source.path)).mtimeMs});}
            catch(error){if(object(error).code!=='ENOENT')throw error;}
        }
        return files.sort((a,b)=>b.modifiedAt-a.modifiedAt||a.path.localeCompare(b.path));
    }
    private async files(root: string, depth: number): Promise<string[]> {
        let entries; try { entries = await readdir(root, { withFileTypes: true }); } catch (error) { if (object(error).code === 'ENOENT') return []; throw error; }
        const result: string[] = [];
        for (const entry of entries) {
            const path = join(root, entry.name);
            if (entry.isDirectory() && depth) result.push(...await this.files(path, depth - 1));
            else if (entry.isFile() && /(?:\.jsonl(?:\.zstd)?|\.meta\.json)$/.test(entry.name)) result.push(path);
        }
        return result;
    }
}
