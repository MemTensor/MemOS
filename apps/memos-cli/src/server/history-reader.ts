import { parentPort, workerData } from 'node:worker_threads';
import { DatabaseSync } from 'node:sqlite';
import type { CodexSnapshot } from '../adapters/codex-cli/types.ts';
import { Store } from '../storage/store.ts';
import { HistoryService, type SelectedHistoryTurn } from './history.ts';
import { CodexCapture, type CodexCaptureOptions, type CodexReadRequest } from './codex-capture.ts';
import { Configuration } from '../config/config.ts';

export interface HistoryReadRequest {
    jobId: number;
    scopeId: string;
    cutoff: string;
    selection: { from: string; limit: number } | { session?: SelectedHistoryTurn[]; keys: string[] };
}
const { path, options } = workerData as { path: string; options: CodexCaptureOptions & {home?: string} };
const store = new Store(new DatabaseSync(path, {readOnly: true}), undefined, options.home);
const history = new HistoryService(store, options);
// Parse each native session once. Transfer small groups of turns so large bodies stay off the event loop.
type Sources = Awaited<ReturnType<HistoryService['readSelectedSources']>>;
let cache: {jobId:number; scopeId:string; cutoff:string; turns:Sources['turns']; snapshots:Map<string, CodexSnapshot[]>} | undefined;
async function readGroup(request: HistoryReadRequest, group: {session?: SelectedHistoryTurn[]; keys:string[]}): Promise<Sources> {
    if (group.session) {
        const sources = await history.readSelectedSources(request.scopeId,group.session,request.cutoff);
        const snapshots = new Map<string,CodexSnapshot[]>();
        for (const source of sources.snapshots) for (const turn of source.turns) {
            const related = snapshots.get(turn.rootTurnId) ?? [];
            related.push({...source,turns:[turn]});
            snapshots.set(turn.rootTurnId,related);
        }
        cache = {jobId:request.jobId, scopeId:request.scopeId, cutoff:request.cutoff, turns:sources.turns, snapshots};
    }
    if (cache?.jobId !== request.jobId || cache.scopeId !== request.scopeId || cache.cutoff !== request.cutoff) throw new Error('历史会话读取已中断');
    const result: Sources = {turns:new Map(),snapshots:[]};
    for (const key of group.keys) {
        const turn = cache.turns.get(key);
        if (turn) result.turns.set(key,turn);
        for (const snapshot of cache.snapshots.get(key) ?? []) result.snapshots.push(snapshot);
        cache.turns.delete(key);
        cache.snapshots.delete(key);
    }
    return result;
}
let capture: CodexCapture | undefined;
async function handle(request: HistoryReadRequest | CodexReadRequest) {
    try {
        if ('id' in request) {
            // Reuse the caller's snapshot without reading or writing configuration files.
            store.config = request.config ? Object.assign(Object.create(Configuration.prototype), {value: request.config}) : undefined;
            capture ??= new CodexCapture(store, options);
            const result = 'capture' in request ? await capture.plan(request.forceDiscovery, request.scan) : await capture.lookup(request);
            parentPort!.postMessage({id: request.id, result, headers: capture.sourceHeaders});
            return;
        }
        const assertActive = () => {
            const job = store.row('SELECT spaceId FROM auto_history_jobs WHERE id=? AND cutoff=?',request.jobId,request.cutoff);
            if (!job) throw new Error('自动历史上传任务已结束');
            return String(job.spaceId);
        };
        const spaceId = assertActive();
        const { scopeId, cutoff, selection } = request;
        const result = 'keys' in selection ? await readGroup(request, selection)
            : await history.selectTurns(scopeId, selection.from, cutoff, selection.limit, assertActive, spaceId);
        parentPort!.postMessage({result});
    } catch (error) {
        parentPort!.postMessage({...('id' in request ? {id: request.id} : {}), error: error instanceof Error ? error.message : String(error)});
    }
}
let reading = Promise.resolve();
parentPort!.on('message', (request: HistoryReadRequest | CodexReadRequest) => {
    reading = reading.then(() => handle(request));
});
