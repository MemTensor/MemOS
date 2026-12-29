import { filterBindRecords } from '../_shared/bind-records.ts';
import { taskRecord } from '../_shared/task-records.ts';
import type { CodexSnapshot, CodexSourceKind, CodexTurn } from './types.ts';

const taskSource = (kind: CodexSourceKind) => kind === 'user' || kind === 'subagent';

/** A real worker and a background review can share a file and root turn.
 * Project each execution before computing completion, child dependencies,
 * source IDs or the upload manifest. Keep incomplete task turns for validation. */
export function codexTaskTurns(source: CodexSnapshot): CodexTurn[] {
    if (!taskSource(source.sourceKind)) return [];
    return source.turns.filter(turn => taskSource(turn.sourceKind ?? source.sourceKind)).map(turn => ({
        ...turn,
        records: filterBindRecords(turn.records).flatMap(record => taskRecord('codex-cli', record) ?? []),
    }));
}
