import { parentPort, workerData } from 'node:worker_threads';
import { DatabaseSync } from 'node:sqlite';
import type { CodexSnapshot } from '../adapters/codex-cli/types.ts';
import { Store } from '../storage/store.ts';
import { HistoryService, type SelectedHistoryTurn } from './history.ts';
import type { CodexCaptureOptions } from './codex-capture.ts';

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
let cache: {jobId:number; turns:Sources['turns']; snapshots:Map<string, CodexSnapshot[]>} | undefined;
async function readGroup(request: HistoryReadRequest, group: {session?: SelectedHistoryTurn[]; keys:string[]}): Promise<Sources> {
    if (group.session) {
        const sources = await history.readSelectedSources(request.scopeId,group.session,request.cutoff);
        const snapshots = new Map<string,CodexSnapshot[]>();
        for (const source of sources.snapshots) for (const turn of source.turns) {
            const related = snapshots.get(turn.rootTurnId) ?? [];
            related.push({...source,turns:[turn]});
            snapshots.set(turn.rootTurnId,related);
        }
        cache = {jobId:request.jobId, turns:sources.turns, snapshots};
    }
    if (cache?.jobId !== request.jobId) throw new Error('历史会话读取已中断');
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
parentPort!.on('message', async (request: HistoryReadRequest) => {
    try {
        const assertActive = () => {
            if (!store.row('SELECT 1 FROM auto_history_jobs WHERE id=? AND cutoff=?',request.jobId,request.cutoff))
                throw new Error('自动历史上传任务已结束');
        };
        assertActive();
        const { scopeId, cutoff, selection } = request;
        const result = 'keys' in selection ? await readGroup(request, selection)
            : await history.selectTurns(scopeId, selection.from, cutoff, selection.limit, assertActive);
        parentPort!.postMessage({result});
    } catch (error) {
        parentPort!.postMessage({error: error instanceof Error ? error.message : String(error)});
    }
});
