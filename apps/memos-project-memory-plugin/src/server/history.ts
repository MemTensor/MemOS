import { createHash } from 'node:crypto';
import { filterBindRecords, isTraceControl } from '../adapters/_shared/bind-records.ts';
import { hasTaskContent } from '../adapters/_shared/message-content.ts';
import { createReadStream } from 'node:fs';
import { open, readFile, readdir, stat } from 'node:fs/promises';
import { homedir } from 'node:os';
import { basename, dirname, join, resolve, sep } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { isDeepStrictEqual } from 'node:util';
import { createZstdDecompress, zstdDecompressSync } from 'node:zlib';
import { isoTime, object, readTranscript, sourceRow, textField } from '../adapters/_shared/transcript.ts';
import { normalizeTaskTrace } from '../adapters/_shared/task-trace.ts';
import { stripImages } from '../adapters/_shared/image-content.ts';
import { readCodexRollout } from '../adapters/codex-cli/rollout.ts';
import type { CodexSnapshot } from '../adapters/codex-cli/types.ts';
import { captureRecords } from '../adapters/opencode-v1/extension/capture.ts';
import { orderCursorTraces } from '../adapters/cursor-cli/source.ts';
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
type Source = { path: string; nativeSessionId: string; cwd: string; startedAt?: string; parentNativeSessionId?: string; doubao?: CompletedDoubaoTurn[]; digests?: Map<string,string> };
type Scan = { status: 'pending' | 'scanning' | 'ready' | 'failed'; recordCount: number; error?: string; warning?: string; cutoff?: string; signature?: string; sources: Source[]; records: HistoryRecord[] };
type HistoricalTurn = { key: string; records: TraceInput[]; completedAt: string; missingCompletionTime?: boolean };
type SessionTurn = HistoricalTurn & { source?: Source; localId?: string };
export type SelectedHistoryTurn = { sessionId: string; turnKey: string; completedAt: string; digest: string | [nativeSessionId: string, sourceId: string, hash: string][]; localId?: string; sources?: Source[] };

/** Scanning retains only source identities and record IDs; content enters SQLite only on explicit import. */
export class HistoryService {
    private closed = false;
    close() { this.closed = true; }
    private scans = new Map<string, Scan>();
    private running = new Map<string, Promise<void>>();
    private doubao?: DoubaoHost;
    private kimiIndex?: { revision:string; sessions:Map<string,Source> };
    private store: Store;
    private options: CodexCaptureOptions & { home?: string };
    constructor(store: Store, options: CodexCaptureOptions & { home?: string } = {}) { this.store = store; this.options = options; }
    status(scopeId: string) {
        const { sources: _sources, records: _records, ...status } = this.scans.get(scopeId) ?? { status: 'pending' as const, recordCount: 0, sources: [], records: [] };
        return status;
    }
    catalog(scopeId: string): HistoryRecord[] { return this.scans.get(scopeId)?.records ?? []; }
    refresh(scopeId: string): Promise<void> {
        if (this.closed) return Promise.resolve();
        const scope = this.store.memory.get(scopeId);
        if (!scope?.spaceIds.length) return Promise.resolve();
        const scan = this.scans.get(scopeId), signature = this.signature(scopeId);
        if (scan && (scan.status !== 'ready' || scan.signature === signature)) return Promise.resolve();
        const current: Scan = scan ?? { status: 'ready', recordCount: 0, sources: [], records: [],
            warning: '仅包含插件已采集会话，可手动扫描本地历史' };
        this.mergeLocalRecords(scope, current);
        current.signature = signature;
        this.scans.set(scopeId, current);
        return Promise.resolve();
    }
    private mergeLocalRecords(scope: MemoryScope, scan: Scan) {
        const local = this.store.rows(`SELECT coalesce(m.originSessionId,s.nativeSessionId) AS nativeSessionId,t.sourceId FROM traces t JOIN sessions s ON s.id=t.sessionId JOIN turns u ON u.id=t.conversationId LEFT JOIN codex_event_meta m ON m.traceId=t.id
WHERE s.objectId=? AND (s.agentType<>'doubao-work' OR s.cwd=?) AND COALESCE(json_extract(t.raw,'$.type'),'') NOT IN ('memos-bind-operation','memos-skill-read') AND u.completedAt IS NOT NULL AND NOT EXISTS(SELECT 1 FROM codex_rounds r WHERE r.conversationId=u.id AND r.captureStatus!='complete')`, scope.id, scope.root)
            .map(row => ({ nativeSessionId: String(row.nativeSessionId), sourceId: String(row.sourceId) }));
        const remaining = scan.records.filter(record => !this.store.isExpiredSource(scope.agentType,record.nativeSessionId,record.sourceId));
        scan.records = [...new Map([...remaining,...local].map(record => [record.sourceId.startsWith('codex:v2:') ? record.sourceId : JSON.stringify(record), record])).values()];
        scan.recordCount = scan.records.length;
    }
    private signature(scopeId: string) {
        return JSON.stringify(this.store.row(`SELECT count(DISTINCT u.id) n,count(t.id) traceCount,max(u.completedAt) completed,max(t.id) trace
FROM sessions s JOIN turns u ON u.sessionId=s.id LEFT JOIN traces t ON t.conversationId=u.id WHERE s.objectId=? AND u.completedAt IS NOT NULL`, scopeId));
    }
    scan(scopeId: string): Promise<void> {
        const running = this.running.get(scopeId);
        if (running) return running;
        const work = this.scanSources(scopeId).finally(() => this.running.delete(scopeId));
        this.running.set(scopeId, work);
        return work;
    }
    private active(scopeId: string, expected?: MemoryScope): MemoryScope {
        if (this.closed) throw new Error('历史扫描已停止');
        const scope = this.store.memory.get(scopeId);
        if (!scope?.spaceIds.length) throw new Error('项目尚未绑定 Space');
        if (!this.store.memory.configured(scope.agentType)) throw new Error('Agent 接入已断开');
        if (scope.agentType === 'doubao-work' && (!scope.enabledAt || !this.store.matchesConnection(scope.connectionId))) throw new Error('豆包工作项目绑定已失效');
        if (expected && (scope.enabledAt !== expected.enabledAt || scope.root !== expected.root)) throw new Error('项目绑定已变化，请重新扫描历史');
        return scope;
    }
    private nativeHistoryAvailable(agentType: string) {
        return ['codex-cli', 'claude-code', 'deepseek-harness', 'pi', 'prime-agent', 'doubao-work', 'opencode-v1', 'opencode-v2', 'kimi-code', 'workbuddy'].includes(agentType);
    }
    /** Read just the native files belonging to one owning session, including Codex subagents. */
    private async sessionTurns(scope: MemoryScope, sources: Source[], cutoff: string, verifySources: boolean) {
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
            for (const turn of await this.turns(scope, source, cutoff)) turns.set(turn.key, {...turn, source});
        }
        this.active(scope.id, scope);
        return {turns,snapshots};
    }
    private async sameSource(scope: MemoryScope, source: Source) {
        if (this.store.memory.resolve(scope.agentType, source.cwd)?.id !== scope.id) return false;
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
        if (scope.agentType.startsWith('opencode-')) {
            const db = new DatabaseSync(source.path, {readOnly:true});
            try {
                const table = db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_v2'").get() ? 'session_v2' : 'session';
                return db.prepare(`SELECT directory FROM ${table} WHERE id=?`).get(source.nativeSessionId)?.directory === source.cwd;
            } finally { db.close(); }
        }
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
        const row = this.store.row(`SELECT u.nativeKey,u.completedAt,r.captureStatus FROM turns u JOIN sessions s ON s.id=u.sessionId
            LEFT JOIN codex_rounds r ON r.conversationId=u.id WHERE u.id=? AND s.objectId=? AND s.nativeSessionId=?
            AND (s.agentType<>'doubao-work' OR s.cwd=?) AND u.completedAt IS NOT NULL`, id, scope.id, sessionId, scope.root);
        if (!row || row.captureStatus && row.captureStatus !== 'complete') return;
        const records = row.captureStatus
            ? this.store.codex.orderedRoundRecords(id).map(record => ({...record,sourceId:'codex:v2:'+record.sourceId}))
            : orderCursorTraces(this.store.rows('SELECT * FROM traces WHERE conversationId=? ORDER BY id',id)
                .map(record => ({...record, sourceId:String(record.sourceId), raw:JSON.parse(String(record.raw)),message:JSON.parse(String(record.message))})));
        return {key:String(row.nativeKey), completedAt:String(row.completedAt), localId:id, records:records as TraceInput[]};
    }
    private evidence(agentType: string, sessionId: string, turn: SessionTurn, cutoff: string, localManifest = false) {
        const records: HistoryRecord[] = [];
        const digest = createHash('sha256'), seen = new Set<string>();
        let invalid = !!turn.missingCompletionTime || !Number.isFinite(Date.parse(turn.completedAt));
        // Without a native file, individual fingerprints let a frozen manifest validate surviving
        // records after retention removes one message. Only local turns with expirable rows need them.
        const local = turn.localId && (localManifest || turn.records.some(record => object(record).isLive === 1))
            ? [] as [string, string, string][] : undefined;
        let first: string | undefined;
        for (const record of turn.records) {
            const message = record.message && stripImages(record.message);
            if (!message || isTraceControl(record) || !hasTaskContent(message) || seen.has(record.sourceId)) continue;
            seen.add(record.sourceId);
            const nativeSessionId = textField(object(record),'originSessionId') ?? sessionId;
            const encoded = JSON.stringify([record.sourceId,message]);
            digest.update(encoded);
            if (this.store.isExpiredRecord(agentType, nativeSessionId, record)) continue;
            local?.push([nativeSessionId,record.sourceId,createHash('sha256').update(encoded).digest('hex')]);
            if (typeof message.chat_time !== 'string' || !Number.isFinite(Date.parse(message.chat_time)) || Date.parse(message.chat_time) > Date.parse(cutoff)) invalid = true;
            else first ??= message.chat_time;
            records.push({nativeSessionId,sourceId:record.sourceId});
        }
        return {records,digest:digest.digest('hex'),local,invalid,first};
    }
    async selectTurns(scopeId: string, from: string, cutoff: string, limit: number, assertActive?: () => void): Promise<{turns:SelectedHistoryTurn[]; skipped:number}> {
        assertActive?.();
        const scope = this.active(scopeId), sources = this.nativeHistoryAvailable(scope.agentType) ? await this.sources(scope) : [];
        assertActive?.();
        this.active(scopeId,scope);
        const byId = new Map(sources.map(source => [source.nativeSessionId,source]));
        const groups = new Map<string,Source[]>();
        for (const source of sources) {
            const seen = new Set<string>();
            let id = source.nativeSessionId;
            while (byId.get(id)?.parentNativeSessionId && !seen.has(id)) { seen.add(id); id = byId.get(id)!.parentNativeSessionId!; }
            const group = groups.get(id) ?? []; group.push(source); groups.set(id, group);
        }
        const localSessions = this.store.rows(`SELECT s.id,s.nativeSessionId FROM sessions s WHERE s.objectId=?
            AND (s.agentType<>'doubao-work' OR s.cwd=?) AND EXISTS (SELECT 1 FROM turns t WHERE t.sessionId=s.id AND t.completedAt IS NOT NULL)`,scopeId,scope.root);
        const local = new Map(localSessions.map(row => [String(row.nativeSessionId),String(row.id)]));
        for (const id of local.keys()) if (!groups.has(id)) groups.set(id,[]);
        type Ranked = SelectedHistoryTurn & {order:number; invalid:boolean};
        let selected: Ranked[] = [];
        const starts = new Map<string,string>();
        const recent = (a:Ranked,b:Ranked) => Date.parse(b.completedAt)-Date.parse(a.completedAt) || a.sessionId.localeCompare(b.sessionId) || b.order-a.order;
        const take = (item:Ranked) => {
            selected.push(item);
            if (selected.length >= limit*2) selected = selected.sort(recent).slice(0,limit);
        };
        for (const [sessionId,group] of groups) {
            await new Promise<void>(resolve => setImmediate(resolve));
            assertActive?.();
            this.active(scopeId,scope);
            const {turns} = await this.sessionTurns(scope,group,cutoff,false);
            const localId = local.get(sessionId), nativeIds = new Set<string>();
            const native: {item:Ranked;time:string}[] = [], stored: typeof native = [];
            const sourceStart = group.find(source => source.nativeSessionId === sessionId)?.startedAt;
            let start: string | undefined;
            const excluded = new Set(this.store.rows(`SELECT nativeTurnId FROM create_turn_exclusions WHERE agentType=? AND nativeSessionId=?
                UNION SELECT nativeTurnId FROM create_contexts WHERE agentType=? AND nativeSessionId=? AND state<>'ready'`,
                scope.agentType,sessionId,scope.agentType,sessionId).map(row=>row.nativeTurnId));
            const consider = (turn:SessionTurn, list:typeof native) => {
                const evidence = this.evidence(scope.agentType,sessionId,turn,cutoff);
                if (!evidence.records.length) return;
                if (excluded.has(turn.key)) return;
                const time = evidence.first ?? turn.completedAt;
                if (!start || time < start) start = time;
                if (Date.parse(turn.completedAt) < Date.parse(from) || Date.parse(turn.completedAt) > Date.parse(cutoff)) return;
                list.push({time,item:{sessionId,turnKey:turn.key,completedAt:turn.completedAt,digest:evidence.local ?? evidence.digest,localId:turn.localId,
                    invalid:evidence.invalid, order:0}});
            };
            let index = 0;
            for (const turn of turns.values()) {
                if (++index % 64 === 0) { await new Promise<void>(resolve=>setImmediate(resolve)); assertActive?.(); this.active(scopeId,scope); }
                if (localId) for (const record of turn.records) nativeIds.add(record.sourceId);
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
            while (a<native.length || b<stored.length) {
                const next = b===stored.length || a<native.length && native[a]!.time<=stored[b]!.time ? native[a++]! : stored[b++]!;
                next.item.order=a+b; take(next.item);
            }
        }
        selected = selected.sort(recent).slice(0,limit).sort((a,b)=>starts.get(a.sessionId)!.localeCompare(starts.get(b.sessionId)!)
            || a.sessionId.localeCompare(b.sessionId) || a.order-b.order);
        const turns: SelectedHistoryTurn[] = [], keys = new Map<string,Set<string>>();
        for (const item of selected) if (!item.invalid && !item.localId) {
            const set = keys.get(item.sessionId) ?? new Set(); set.add(item.turnKey); keys.set(item.sessionId,set);
        }
        for (const {order:_order,invalid,...item} of selected) {
            if (invalid) continue;
            const sessionKeys = keys.get(item.sessionId);
            if (sessionKeys) {
                item.sources = groups.get(item.sessionId)!.map(source=>source.doubao
                    ? {...source,doubao:source.doubao.filter(turn=>sessionKeys.has(turn.questionId))} : source);
                keys.delete(item.sessionId);
            }
            turns.push(item);
        }
        return {turns, skipped:selected.length-turns.length};
    }
    async readSelectedSources(scopeId: string, selected: SelectedHistoryTurn[], cutoff: string) {
        const scope = this.active(scopeId);
        const keys = new Set(selected.filter(item=>!item.localId).map(item=>item.turnKey));
        const sources = selected.find(item=>item.sources)?.sources ?? [];
        let native;
        try { native = await this.sessionTurns(scope,sources,cutoff,true); }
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
        readSources?: () => ReturnType<HistoryService['readSelectedSources']>) {
        assertActive?.();
        const records: HistoryRecord[] = [];
        if (!selected.length) return {records,skipped:0};
        const scope = this.active(scopeId), sessionId = selected[0]!.sessionId;
        if (selected.some(item=>item.sessionId!==sessionId)) throw new Error('历史上传每批只读取同一会话');
        const sources = selected.find(item=>item.sources)?.sources ?? [];
        const owner = this.store.row('SELECT objectId FROM sessions WHERE agentType=? AND nativeSessionId=?',scope.agentType,sessionId);
        if (owner && owner.objectId !== scopeId) return {records,skipped:selected.length};
        if (sources.length && !sources.some(source=>source.nativeSessionId===sessionId && this.store.memory.resolve(scope.agentType,source.cwd)?.id===scopeId))
            return {records,skipped:selected.length};
        this.store.requireCaptureSpace();
        const native = await (readSources ? readSources() : this.readSelectedSources(scopeId,selected,cutoff));
        assertActive?.();
        this.active(scopeId,scope);
        const accepted = new Map<string, {turn:SessionTurn; evidence:ReturnType<HistoryService['evidence']>}>();
        for (const [index,item] of selected.entries()) {
            if (index % 64 === 0) { await new Promise<void>(resolve=>setImmediate(resolve)); assertActive?.(); this.active(scopeId,scope); }
            const turn = item.localId ? this.storedTurn(scope,sessionId,item.localId) : native.turns.get(item.turnKey);
            if (!turn || turn.key!==item.turnKey || turn.completedAt!==item.completedAt || Date.parse(turn.completedAt)>Date.parse(cutoff)) continue;
            const evidence = this.evidence(scope.agentType,sessionId,turn,cutoff,Array.isArray(item.digest));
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
                    evidence.records = evidence.records.filter(record => allowed.has(JSON.stringify(record)));
                }
                catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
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
                for (const record of ordered.records) records.push(record);
            } else for (const record of evidence.records) records.push(record);
        }
        return {records:records.filter(record=>!this.store.isExpiredSource(scope.agentType,record.nativeSessionId,record.sourceId)),skipped};
    }
    private async scanSources(scopeId: string) {
        const scan: Scan = { status: 'scanning', recordCount: 0, cutoff: new Date().toISOString(), signature: this.signature(scopeId), sources: [], records: [] };
        this.scans.set(scopeId, scan);
        try {
            const scope = this.active(scopeId);
            const supported = this.nativeHistoryAvailable(scope.agentType);
            scan.sources = supported ? await this.sources(scope) : [];
            if (!supported) scan.warning = '仅包含插件已采集会话，该 Agent 未提供本地历史读取接口';
            else if (!scan.sources.length) scan.warning = '未发现可读取的本地历史文件，仅包含插件已采集会话';
            if (scope.agentType === 'codex-cli') {
                const snapshots = await this.codex(scan, scope);
                scan.records = snapshots.flatMap(snapshot => snapshot.turns.flatMap(turn => turn.records.filter(record => hasTaskContent(stripImages(record.message))).map(record => ({ nativeSessionId: record.originSessionId || snapshot.nativeSessionId, sourceId: `codex:v2:${JSON.stringify([record.originSessionId || snapshot.nativeSessionId, record.sourceId])}` }))));
            } else {
                for (const source of scan.sources) {
                    const turns = await this.turns(scope, source, scan.cutoff!);
                    if (source.doubao) source.digests = new Map(turns.map(turn => [turn.key, this.doubaoDigest(turn)]));
                    source.startedAt = turns.flatMap(turn => turn.records.map(record => record.message?.chat_time)).filter((time): time is string => typeof time === 'string').sort()[0];
                    for (const turn of turns) scan.records.push(...turn.records.filter(record => record.message && hasTaskContent(stripImages(record.message)) && !this.store.isExpiredRecord(scope.agentType,source.nativeSessionId,record)).map(record => ({ nativeSessionId: source.nativeSessionId, sourceId: record.sourceId })));
                }
            }
            await this.validateSources(scope, scan.sources);
            this.mergeLocalRecords(scope, scan);
            scan.signature = this.signature(scopeId);
            scan.status = 'ready';
        } catch (error) { scan.status = 'failed'; scan.error = error instanceof Error ? error.message : String(error); }
    }
    async materialize(scopeId: string, sessions?: Set<string>): Promise<HistoryRecord[]> {
        this.store.requireCaptureSpace();
        const scope = this.active(scopeId), scan = this.scans.get(scopeId);
        if (scan?.status !== 'ready') throw new Error('历史会话尚未扫描完成');
        await this.validateSources(scope, scan.sources);
        const selected = sessions ? { ...scan, sources: scan.sources.filter(source => sessions.has(source.nativeSessionId)) } : scan;
        const allowed = new Set(scan.records.map(record => JSON.stringify(record)));
        if (scope.agentType === 'codex-cli') {
            const snapshots = await this.codex(selected, scope);
            for (const snapshot of snapshots) {
                this.store.codex.filterExpired(snapshot);
                snapshot.sourcePath = `history:${snapshot.sourcePath}`;
                for (const turn of snapshot.turns) turn.records = turn.records.filter(record => isTraceControl(record) || allowed.has(JSON.stringify({ nativeSessionId: record.originSessionId || snapshot.nativeSessionId, sourceId: `codex:v2:${JSON.stringify([record.originSessionId || snapshot.nativeSessionId, record.sourceId])}` })));
                snapshot.turns = snapshot.turns.filter(turn => turn.records.some(record => !isTraceControl(record)));
            }
            await this.validateSources(scope, scan.sources);
            this.store.requireCaptureSpace();
            this.store.codex.apply(snapshots, { historical: true, requireBinding: true });
        } else {
            for (const source of selected.sources) {
                const turns = (await this.turns(scope, source, scan.cutoff!)).filter(turn => turn.records.some(record => allowed.has(JSON.stringify({ nativeSessionId: source.nativeSessionId, sourceId: record.sourceId }))));
                this.active(scopeId, scope);
                if (this.store.memory.resolve(scope.agentType, source.cwd)?.id !== scopeId) throw new Error('历史会话项目归属已变化，请重新扫描');
                if (!turns.length) continue;
                if (source.doubao) {
                    await this.validateSources(scope, [source]);
                    this.store.db.exec('BEGIN');
                    try {
                        this.importTurns(scope, source, turns, allowed);
                        this.store.db.exec('COMMIT');
                    } catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
                } else this.importTurns(scope, source, turns, allowed);
            }
        }
        return scan.records.filter(record => (!sessions || sessions.has(record.nativeSessionId)) && allowed.has(JSON.stringify(record)) && !this.store.isExpiredSource(scope.agentType,record.nativeSessionId,record.sourceId));
    }
    private importTurns(scope: MemoryScope, source: Source, turns: HistoricalTurn[], allowed: Set<string>) {
        const session = this.store.registerSession({ agentType: scope.agentType, nativeSessionId: source.nativeSessionId, cwd: source.cwd });
        if (source.doubao && (session.cwd !== scope.root || session.objectId !== scope.id)) throw new Error('豆包工作会话已关联其他项目，请重新扫描');
        let consistent = true;
        for (const item of turns) {
            this.store.requireCaptureSpace();
            const records = item.records.filter(record => {
                if (!this.store.isExpiredRecord(scope.agentType,source.nativeSessionId,record)) return true;
                allowed.delete(JSON.stringify({nativeSessionId:source.nativeSessionId,sourceId:record.sourceId}));
                return false;
            });
            if (!records.some(record => !isTraceControl(record) && allowed.has(JSON.stringify({nativeSessionId:source.nativeSessionId,sourceId:record.sourceId})))) continue;
            const existing = records.map(record => this.store.row('SELECT id,conversationId,raw,message FROM traces WHERE sessionId=? AND sourceId=source_key(?)', session.id, record.sourceId));
            if (source.doubao) this.checkStoredDoubao(session.id, item);
            const conversations = new Set(existing.flatMap(record => record?.conversationId ? [String(record.conversationId)] : []));
            const knownTurn = conversations.size === 1 ? this.store.row('SELECT id FROM turns WHERE id=?', [...conversations][0]!) : undefined;
            const turn = knownTurn ?? this.store.startTurn(session.id, item.key, false);
            for (const [index, input] of records.entries()) {
                if (!isTraceControl(input) && !allowed.has(JSON.stringify({ nativeSessionId: source.nativeSessionId, sourceId: input.sourceId }))) continue;
                const record = isTraceControl(input) ? input : stripImages(normalizeTaskTrace(scope.agentType, input));
                if (!record?.message || !isTraceControl(record) && !hasTaskContent(record.message)) continue;
                if (Array.isArray(object(input.raw).bindCallIds)) record.raw = { ...object(record.raw), bindCallIds: object(input.raw).bindCallIds };
                if (existing[index] && this.store.restoreTrace(Number(existing[index]!.id), record)) continue;
                if (scope.agentType === 'workbuddy' && this.store.mergeWorkBuddyTrace(session, record)) {
                    const merged = this.store.row("SELECT json_extract(message,'$.chat_time') AS time FROM traces WHERE sessionId=? AND sourceId=source_key(?)", session.id, input.sourceId);
                    if (record.message.chat_time && merged?.time !== record.message.chat_time) consistent = false;
                    continue;
                }
                if (existing[index] && record.message.chat_time !== JSON.parse(String(existing[index]!.message)).chat_time) consistent = false;
                this.store.db.prepare('INSERT OR IGNORE INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)')
                    .run(session.id, String(turn.id), this.store.sourceKey(record.sourceId), JSON.stringify(record.raw), JSON.stringify(record.message), new Date().toISOString());
            }
            this.store.db.prepare('UPDATE turns SET completedAt=COALESCE(completedAt,?) WHERE id=?').run(item.completedAt, String(turn.id));
        }
        if (scope.agentType === 'workbuddy') this.store.refreshUnsentBatches(session.id);
        return consistent;
    }
    private doubaoDigest(turn: HistoricalTurn) {
        return createHash('sha256').update(JSON.stringify(turn)).digest('hex');
    }
    private checkStoredDoubao(sessionId: string, turn: HistoricalTurn) {
        const stored = this.store.rows('SELECT t.sourceId,t.message FROM traces t JOIN turns u ON u.id=t.conversationId WHERE t.sessionId=? AND u.nativeKey=turn_key(?)', sessionId, turn.key);
        const rows = new Map(turn.records.map(input => {
            const record = isTraceControl(input) ? input : stripImages(normalizeTaskTrace('doubao-work', input));
            return [input.sourceId, JSON.stringify(record?.message)];
        }));
        if (stored.some(row => rows.get(String(row.sourceId)) !== row.message)
            || turn.records.some(record => this.store.row('SELECT 1 FROM traces t LEFT JOIN turns u ON u.id=t.conversationId WHERE t.sessionId=? AND t.sourceId=source_key(?) AND u.nativeKey IS NOT turn_key(?)', sessionId, record.sourceId, turn.key)))
            throw new Error('豆包工作历史轨迹与已有本地记录冲突，请重新扫描');
    }
    async *materializeSessions(scopeId: string) {
        const scan = this.scans.get(scopeId);
        if (scan?.status !== 'ready') throw new Error('历史会话尚未扫描完成');
        const sources = new Map(scan.sources.map(source => [source.nativeSessionId, source]));
        const groups = new Map<string, Set<string>>();
        for (const id of new Set([...scan.records.map(record => record.nativeSessionId), ...sources.keys()])) {
            let root = id;
            const seen = new Set<string>();
            while (sources.get(root)?.parentNativeSessionId && !seen.has(root)) { seen.add(root); root = sources.get(root)!.parentNativeSessionId!; }
            const group = groups.get(root) ?? new Set<string>(); group.add(id); groups.set(root, group);
        }
        const times = new Map<string, string>();
        for (const [root, ids] of groups) {
            const values = [...ids].flatMap(id => {
                const source = sources.get(id);
                const local = this.store.rows("SELECT json_extract(t.message,'$.chat_time') AS time FROM traces t JOIN sessions s ON s.id=t.sessionId WHERE s.nativeSessionId=? AND s.objectId=?", id, scopeId);
                return [source?.startedAt, ...local.map(row => row.time)].filter((time): time is string => typeof time === 'string');
            });
            times.set(root, values.sort()[0] ?? '');
        }
        for (const [root, ids] of [...groups].sort(([a], [b]) => times.get(a)!.localeCompare(times.get(b)!) || a.localeCompare(b))) {
            this.active(scopeId);
            yield await this.materialize(scopeId, ids);
        }
    }
    private async validateSources(scope: MemoryScope, sources: Source[]) {
        this.active(scope.id, scope);
        if (sources.length || scope.agentType === 'doubao-work') {
            const current = await this.sources(scope);
            for (const source of sources) if (!current.some(candidate => candidate.path === source.path && candidate.cwd === source.cwd && candidate.nativeSessionId === source.nativeSessionId
                && (!source.doubao || source.doubao.every(turn => candidate.doubao?.some(now => now.questionId === turn.questionId
                    && now.answerId === turn.answerId && now.startedAt === turn.startedAt && now.endedAt === turn.endedAt)))))
                throw new Error('历史会话项目归属或源身份已变化，请重新扫描');
        }
        this.active(scope.id, scope);
    }
    private async sources(scope: MemoryScope): Promise<Source[]> {
        if (scope.agentType === 'doubao-work') {
            if (!await adapterInstalled(doubaoProfile, {home: this.options.home})) throw new Error('豆包工作接入尚未安装');
            this.active(scope.id, scope);
            this.doubao ??= new DoubaoHost(this.options.home);
            await this.doubao.refresh();
            this.active(scope.id, scope);
            const sessions = new Map<string, Source>();
            for (const turn of this.doubao.completed()) {
                if (turn.root !== scope.root || this.store.memory.resolve('doubao-work', turn.root)?.id !== scope.id) continue;
                const known = this.store.row('SELECT cwd,objectId FROM sessions WHERE agentType=? AND nativeSessionId=?', 'doubao-work', turn.sessionId);
                if (known && (known.cwd !== turn.root || known.objectId !== scope.id)) continue;
                let source = sessions.get(turn.sessionId);
                if (!source) {
                    source = {path:join(doubaoSessionsPath(this.options.home),turn.sessionId), cwd:turn.root, nativeSessionId:turn.sessionId, doubao:[]};
                    sessions.set(turn.sessionId, source);
                }
                source.doubao!.push(turn);
            }
            return [...sessions.values()];
        }
        if (scope.agentType === 'prime-agent') return (await primeSources(this.options.home)).filter(source => source.cwd === scope.root);
        const home = this.options.home ?? homedir();
        const base = (variable: string, fallback: string) => this.options.home ? join(home, fallback) : process.env[variable] || join(home, fallback);
        if (scope.agentType === 'codex-cli') {
            const roots = this.options.codexRoots ?? [join(base('CODEX_HOME', '.codex'), 'sessions'), join(base('CODEX_HOME', '.codex'), 'archived_sessions')];
            const headers = [];
            for (const root of roots) for (const path of await sourceFiles(root)) {
                const header = await sourceHeader(path); if (header) headers.push(header);
            }
            const selected = new Set(headers.filter(header => header.sourceKind === 'user' && this.store.memory.resolve(scope.agentType, header.cwd)?.id === scope.id).map(header => header.id));
            let prior = -1;
            while (prior !== selected.size) { prior = selected.size; for (const header of headers) if (header.sourceKind === 'subagent' && header.parent && selected.has(header.parent)) selected.add(header.id); }
            return headers.filter(header => selected.has(header.id)).map(header => ({ path: header.path, nativeSessionId: header.id, cwd: header.cwd, parentNativeSessionId: header.parent }));
        }
        if (scope.agentType.startsWith('opencode-')) {
            const data = this.options.home ? join(home, '.local/share') : process.env.XDG_DATA_HOME || join(home, '.local/share');
            const path = join(data, 'opencode', 'opencode.db');
            let db: DatabaseSync; try { db = new DatabaseSync(path, { readOnly: true }); } catch (error) { if (object(error).code === 'ERR_SQLITE_ERROR' && String(error).includes('unable to open')) return []; throw error; }
            try {
                const table = db.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name='session_v2'").get() ? 'session_v2' : 'session';
                return db.prepare(`SELECT id,directory FROM ${table}`).all().filter(row => this.store.memory.resolve(scope.agentType, String(row.directory))?.id === scope.id).map(row => ({ path, nativeSessionId: String(row.id), cwd: String(row.directory) }));
            } finally { db.close(); }
        }
        if (scope.agentType === 'kimi-code') return [...(await this.kimiSources()).values()]
            .filter(source=>this.store.memory.resolve(scope.agentType,source.cwd)?.id === scope.id);
        const root = scope.agentType === 'deepseek-harness'  ? join(base('DSH_HOME', '.dsh'), 'sessions')
            : scope.agentType === 'pi' ? join(base('PI_CODING_AGENT_DIR', '.pi/agent'), 'sessions')
            : scope.agentType === 'claude-code' ? join(base('CLAUDE_CONFIG_DIR', '.claude'), 'projects')
            : scope.agentType === 'workbuddy' ? join(await workbuddyConfigDir(this.options.home), 'projects') : undefined;
        if (!root) throw new Error(`${scope.agentType} 暂无可验证的本地历史读取器，不能上传历史会话`);
        let paths = await this.files(root, scope.agentType === 'deepseek-harness' ? 2 : 1);
        if (scope.agentType === 'deepseek-harness') {
            paths = paths.filter(path => /\/session(?:\.v\d+)?\.jsonl(?:\.zstd)?$/.test(path));
            paths.sort((a, b) => Number(/\.v(\d+)/.exec(b)?.[1] ?? 0) - Number(/\.v(\d+)/.exec(a)?.[1] ?? 0) || Number(b.endsWith('.zstd')) - Number(a.endsWith('.zstd')));
            paths = [...new Map(paths.reverse().map(path => [dirname(path), path])).values()];
        }
        const result: Source[] = [];
        for (const path of paths) {
            if (path.endsWith('.meta.json')) {
                const metadata = object(JSON.parse(await readFile(path, 'utf8'))), cwd = textField(metadata, 'cwd');
                const nativeSessionId = textField(metadata, 'sessionId', 'session_id', 'id') ?? basename(path, '.meta.json');
                if (cwd && this.store.memory.resolve(scope.agentType, cwd)?.id === scope.id) result.push({ path: path.replace(/\.meta\.json$/, '.jsonl'), nativeSessionId, cwd: resolve(cwd) });
                continue;
            }
            const lines = (await this.header(path)).split('\n');
            for (const line of lines) {
                if (!line.trim()) continue;
                let row; try { row = object(JSON.parse(line)); } catch { continue; }
                const cwd = textField(row, 'cwd');
                if (!cwd) continue;
                const nativeSessionId = textField(row, 'sessionId', 'session_id', 'id');
                if (nativeSessionId && this.store.memory.resolve(scope.agentType, cwd)?.id === scope.id) result.push({ path, nativeSessionId, cwd: resolve(cwd), startedAt:isoTime(row.timestamp ?? row.createdAt) });
                break;
            }
        }
        return [...new Map(result.map(source => [source.path, source])).values()];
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
    private async codex(scan: Pick<Scan, 'sources' | 'cutoff'>, scope: MemoryScope): Promise<CodexSnapshot[]> {
        const snapshots: CodexSnapshot[] = [];
        for (const source of scan.sources) {
            this.active(scope.id, scope);
            const { snapshot } = await readCodexRollout(source.path);
            source.startedAt = snapshot.startedAt ?? snapshot.turns.map(turn => turn.startedAt).filter((time): time is string => typeof time === 'string').sort()[0];
            if (snapshot.parentNativeSessionId !== source.parentNativeSessionId || snapshot.nativeSessionId !== source.nativeSessionId || snapshot.cwd !== source.cwd) throw new Error('历史会话源身份已变化，请重新扫描');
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
            if (group.some(item => item.turn.status === 'running' || !item.turn.completedAt || item.turn.completedAt > scan.cutoff! || item.turn.gaps.length || item.snapshot.gaps.length)) continue;
            if (group.some(item => item.turn.expectedChildren.some(child => child.status !== 'failed' && !group.some(candidate => candidate.snapshot.nativeSessionId !== item.snapshot.nativeSessionId && (candidate.snapshot.nativeSessionId === child.agentId || !!child.agentPath && candidate.snapshot.agentPath === child.agentPath))))) continue;
            for (const item of group) complete.add(item.turn);
        }
        return snapshots.map(snapshot => ({ ...snapshot, turns: snapshot.turns.filter(turn => complete.has(turn)) })).filter(snapshot => snapshot.turns.length);
    }
    private async turns(scope: MemoryScope, source: Source, cutoff: string): Promise<HistoricalTurn[]> {
        const turns = (await this.sourceTurns(scope, source, cutoff)).map(turn => ({ ...turn, records: filterBindRecords(turn.records.map(record => ({ ...record, nativeTurnId: record.nativeTurnId ?? turn.key }))) }));
        if (source.digests) {
            if (source.digests.size !== turns.length || turns.some(turn => source.digests!.get(turn.key) !== this.doubaoDigest(turn)))
                throw new Error('豆包工作历史轨迹已变化，请重新扫描');
        }
        return turns;
    }
    private async sourceTurns(scope: MemoryScope, source: Source, cutoff: string): Promise<HistoricalTurn[]> {
        this.active(scope.id, scope);
        if (source.doubao) {
            const turns: HistoricalTurn[] = [];
            for (const turn of source.doubao) {
                if (turn.endedAt > Date.parse(cutoff) || source.digests && !source.digests.has(turn.questionId)) continue;
                this.active(scope.id, scope);
                const records = await readDoubaoTurn(turn, this.options.home);
                if (records?.length) turns.push({key:turn.questionId, records, completedAt:new Date(turn.endedAt).toISOString()});
            }
            return turns;
        }
        if (scope.agentType === 'prime-agent') {
            const before = await stat(source.path);
            const snapshot = await readPrimeSession(source.path);
            if (snapshot.nativeSessionId !== source.nativeSessionId || snapshot.cwd !== source.cwd) throw new Error('Prime 历史会话身份发生变化');
            if (snapshot.partial || !primeIdle(snapshot, await primeStatus(this.options.home))) return [];
            const after = await stat(source.path);
            if (before.dev !== after.dev || before.ino !== after.ino || before.size !== after.size || before.mtimeMs !== after.mtimeMs)
                throw new Error('Prime 历史会话读取期间发生变化，请重新扫描');
            return snapshot.turns.filter((turn): turn is HistoricalTurn => !!turn.completedAt && turn.completedAt <= cutoff
                && turn.records.every(record => typeof record.message?.chat_time === 'string' && record.message.chat_time <= cutoff));
        }
        if (scope.agentType.startsWith('opencode-')) return this.openCodeTurns(scope, source, cutoff);
        const rows = ['claude-code', 'kimi-code', 'workbuddy'].includes(scope.agentType) ? await readTranscript(source.path, `${scope.agentType}:${source.nativeSessionId}`)
            : (await this.content(source.path)).split('\n').filter(Boolean).flatMap((line, index) => {
                try { const raw = sourceRow(object(JSON.parse(line))); return [{ raw, sourceId: scope.agentType === 'pi' ? `entry:${raw.id}` : `event:${raw.seq ?? index}` }]; }
                catch { return []; }
            });
        const turns: HistoricalTurn[] = [];
        let records: TraceInput[] = [], key = '', completedAt: string | undefined, missingCompletionTime = false;
        const finish = () => { if (records.length && completedAt) turns.push({ key, records, completedAt, ...(missingCompletionTime ? {missingCompletionTime} : {}) }); missingCompletionTime = false; records = []; key = ''; completedAt = undefined; };
        for (const input of rows) {
            const raw = object(input.raw), record = normalizeTaskTrace(scope.agentType, input);
            const time = typeof record?.message?.chat_time === 'string' ? record.message.chat_time : isoTime(raw.timestamp ?? object(raw.data).timestamp);
            if (time && time > cutoff) continue;
            if (record?.message?.role === 'user') { finish(); key = record.nativeTurnId ?? textField(object(raw.data), 'id') ?? textField(raw, 'uuid', 'id') ?? record.sourceId; }
            if (record && key) { records.push(record); completedAt = undefined; }
            if (['function_call', 'function_call_result', 'tool.call.started', 'tool.result'].includes(String(raw.type))) completedAt = undefined;
            const stop = object(raw.message).stop_reason ?? object(raw.message).stopReason;
            if (['turn/end', 'turn.end', 'turn.completed', 'turn.finished'].includes(String(raw.type)) || ['end_turn', 'stop', 'error', 'aborted'].includes(String(stop)) || scope.agentType === 'workbuddy' && record?.message?.role === 'assistant' && raw.status === 'completed') { completedAt = time ?? cutoff; missingCompletionTime = !time; }
        }
        finish();
        return turns.map(turn => ({ ...turn, records: turn.records.map(record => ({ ...record, nativeTurnId: record.nativeTurnId ?? turn.key })) }));
    }
    private openCodeTurns(scope: MemoryScope, source: Source, cutoff: string): HistoricalTurn[] {
        const db = new DatabaseSync(source.path, { readOnly: true });
        try {
            const tables = new Set(db.prepare("SELECT name FROM sqlite_master WHERE type='table'").all().map(row => String(row.name)));
            const table = tables.has('message') ? 'message' : tables.has('message_v2') ? 'message_v2' : tables.has('session_message') ? 'session_message' : undefined;
            if (!table) throw new Error('OpenCode 本地数据库尚无可读取的消息表');
            const turns: HistoricalTurn[] = [];
            let records: TraceInput[] = [], key = '', completedAt: string | undefined;
            const finish = () => { if (key && records.length && completedAt) turns.push({ key, records, completedAt }); records = []; completedAt = undefined; };
            for (const row of db.prepare(`SELECT * FROM ${table} WHERE session_id=? ORDER BY time_created,id`).all(source.nativeSessionId)) {
                const info: Record<string, unknown> = { ...object(JSON.parse(String(row.data))), id: String(row.id), sessionID: source.nativeSessionId };
                const role = textField(info, 'role') ?? String(row.type ?? '');
                if (!['user', 'assistant'].includes(role)) continue;
                const time = isoTime(object(info.time).created ?? row.time_created);
                if (time && time > cutoff) continue;
                if (role === 'user') { finish(); key = String(row.id); }
                if (!key) continue;
                const partTable = tables.has('part') ? 'part' : tables.has('part_v2') ? 'part_v2' : undefined;
                const parts = partTable ? db.prepare(`SELECT * FROM ${partTable} WHERE message_id=? ORDER BY time_created,id`).all(row.id!).map(part => ({ ...object(JSON.parse(String(part.data))), id: String(part.id), messageID: String(row.id), sessionID: source.nativeSessionId })) : info.content ?? info.parts ?? info.text ?? '';
                // Older imports kept the whole native message under one ID. Reuse that retained
                // row when present. New imports share the extension's per-part IDs and timestamps.
                const legacy = this.store.row(`SELECT t.sourceId FROM traces t JOIN sessions s ON s.id=t.sessionId
                    WHERE s.objectId=? AND s.nativeSessionId=? AND (json_extract(t.raw,'$.data.message.id')=? OR json_extract(t.raw,'$.info.id')=?) LIMIT 1`,
                    scope.id, source.nativeSessionId, String(row.id), String(row.id));
                if (legacy) records.push({sourceId:String(legacy.sourceId),nativeTurnId:key,raw:{info,parts},
                    message:{...info,role,content:parts as string | unknown[],...(time && {chat_time:time})}});
                else records.push(...captureRecords({...sourceRow(info),role,chat_time:time},
                    typeof parts === 'string' || Array.isArray(parts) ? parts : [],key));
                completedAt = undefined;
                const completion = isoTime(object(info.time).completed);
                if (role === 'assistant' && completion && completion <= cutoff && info.finish !== 'tool-calls') completedAt = completion;
            }
            finish(); return turns;
        } finally { db.close(); }
    }
    private async header(path: string): Promise<string> {
        const file = createReadStream(path, { highWaterMark: 16384 });
        const stream = path.endsWith('.zstd') ? file.pipe(createZstdDecompress()) : file;
        file.on('error', error => stream.destroy(error));
        let buffer = '', header = '';
        try {
            for await (const bytes of stream) {
                buffer += Buffer.from(bytes).toString('utf8');
                let end: number;
                while ((end = buffer.indexOf('\n')) >= 0) {
                    const line = buffer.slice(0, end); buffer = buffer.slice(end + 1); header += line + '\n';
                    try { if (textField(object(JSON.parse(line)), 'cwd')) return header; } catch { /* Header may precede a concurrently appended row. */ }
                    if (header.length > 65536) return header;
                }
                if (buffer.length > 4 * 1024 * 1024) throw new Error('历史会话头部过大');
            }
            return header;
        } finally { file.destroy(); stream.destroy(); }
    }
    private async content(path: string) { const bytes = await readFile(path); return (path.endsWith('.zstd') ? zstdDecompressSync(bytes) : bytes).toString('utf8'); }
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
