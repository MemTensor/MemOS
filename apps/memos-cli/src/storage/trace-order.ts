import { object } from '../adapters/_shared/transcript.ts';
import type { Message } from '../adapters/types.ts';

type TimedTrace<T> = { row: T; message: Message; raw: Record<string, unknown>; time: number };

/** Native message parts, parent links and tool calls take precedence over clocks. */
function orderTimedRun<T>(run: TimedTrace<T>[]) {
    const calls = new Map<string, number>(), origins = new Map<unknown, number>();
    const edges: [number, number][] = [];
    const nodes = run.map(({row, message, raw, time}, index) => {
        const blocks = Array.isArray(message.content) ? message.content.map(object) : [];
        const previous = origins.get(raw.id);
        if (previous !== undefined) edges.push([previous, index]);
        if (raw.id != null) origins.set(raw.id, index);
        for (const call of [...(Array.isArray(message.tool_calls) ? message.tool_calls.map(object) : []), ...blocks.filter(b =>
            ['tool_use', 'tool-call', 'tool_call', 'toolCall', 'function_call'].includes(String(b.type)))]) {
            const id = call.id ?? call.toolCallId ?? call.call_id;
            if (typeof id === 'string') calls.set(id, index);
        }
        const results = [message.tool_call_id, message.toolCallId, ...blocks.filter(b =>
            b.type === 'tool_result' || b.type === 'tool-result').map(b => b.tool_use_id ?? b.toolCallId)];
        return { row, index, raw, results, time };
    });
    const sequence = nodes.filter(node => Number.isInteger(node.raw.seq)).sort((a,b) => Number(a.raw.seq) - Number(b.raw.seq));
    for (let i = 1; i < sequence.length; i++) edges.push([sequence[i-1].index, sequence[i].index]);
    for (const { index, raw, results } of nodes) {
        const parent = origins.get(raw.parentId);
        if (parent !== undefined) edges.push([parent, index]);
        for (const id of results) {
            const call = typeof id === 'string' ? calls.get(id) : undefined;
            if (call !== undefined) edges.push([call, index]);
        }
    }
    nodes.sort((a,b) => a.time - b.time);
    const positions = new Map(nodes.map(({index},i) => [index,i]));
    if (edges.every(([a,b]) => positions.get(a)! <= positions.get(b)!)) return nodes.map(node => node.row);
    // Independent messages have no implied ordering beyond the proven edges above.
    const ordered = orderTraceRecords(nodes.map(({row,index}) => ({row,sourceId:String(index),originSessionId:String(index)})),
        edges.map(([a,b]) => [String(a),String(b)]));
    return (ordered.cyclic ? run : ordered.records).map(node => node.row);
}

// The caller supplies one complete turn. Keep native Codex and Cursor ordering intact.
export function orderTurnTraces<T extends { message?: unknown; raw?: unknown; canonicalSourceId?: unknown }>(rows: T[]): T[] {
    if (rows.length < 2) return rows;
    const result: T[] = [], run: TimedTrace<T>[] = [];
    const flush = () => {
        if (run.length === 1) result.push(run[0].row);
        else if (run.length) for (const row of orderTimedRun(run)) result.push(row);
        run.length = 0;
    };
    let prompt: T | undefined;
    for (const row of rows) {
        const raw = object(typeof row.raw === 'string' ? JSON.parse(row.raw) : row.raw);
        if (row.canonicalSourceId || Number.isInteger(raw.sourceOrdinal) || Number.isInteger(raw.sourcePart)) return rows;
        const message = row.message as Message | undefined;
        if (!prompt && message?.role === 'user') {
            prompt = row;
            continue;
        }
        // An unknown clock or a follow-up user message is a boundary, never a sort key.
        const time = typeof message?.chat_time === 'string' ? Date.parse(message.chat_time) : NaN;
        if (message && message.role !== 'user' && Number.isFinite(time)) run.push({row, raw, message, time});
        else { flush(); result.push(row); }
    }
    flush();
    if (prompt) result.unshift(prompt);
    return result;
}

/** Preserve the input order among records available after enforcing native order and causal edges. */
export function orderTraceRecords<T extends Record<string, unknown>>(records: T[], extraEdges: [string, string][] = []): { records: T[]; cyclic: boolean } {
    const key = (row: T) => String(row.sourceId ?? row.id);
    const byId = new Map(records.map(row => [key(row), row]));
    const edges = new Map<string, Set<string>>(), incoming = new Map(records.map(row => [key(row), 0]));
    const edge = (from: string, to: string) => {
        if (from === to || !byId.has(from) || !byId.has(to)) return;
        const next = edges.get(from) ?? new Set<string>();
        if (!next.has(to)) { next.add(to); edges.set(from, next); incoming.set(to, incoming.get(to)! + 1); }
    };
    const sources = new Map<string, T[]>();
    for (const row of records) {
        const source = `${row.originSessionId ?? row.sessionId}\0${row.nativeTurnId ?? ''}`;
        const group = sources.get(source) ?? []; group.push(row); sources.set(source, group);
    }
    const positions = new Map(records.map((row, index) => [row, index]));
    const compare = (left: T, right: T) => positions.get(left)! - positions.get(right)!;
    const calls = new Map<string, string>();
    const callKey = (row: T, id: unknown) => `${row.originSessionId}\0${row.nativeTurnId}\0${id}`;
    for (const group of sources.values()) {
        group.sort((left, right) => Number(left.sourceOrdinal ?? 0) - Number(right.sourceOrdinal ?? 0) || compare(left, right));
        for (let index = 1; index < group.length; index++) edge(key(group[index - 1]!), key(group[index]!));
    }
    for (const row of records) {
        const message = row.message as { tool_calls?: { id?: string }[] } | undefined;
        for (const call of message?.tool_calls ?? []) if (call.id) calls.set(callKey(row, call.id), key(row));
    }
    for (const row of records) {
        const message = row.message as { tool_call_id?: string } | undefined;
        const call = message?.tool_call_id ? calls.get(callKey(row, message.tool_call_id)) : undefined;
        if (call) edge(call, key(row));
    }
    for (const [from, to] of extraEdges) edge(from, to);
    const ready = records.filter(row => incoming.get(key(row)) === 0).sort(compare), ordered: T[] = [];
    while (ready.length) {
        const row = ready.shift()!; ordered.push(row);
        for (const next of edges.get(key(row)) ?? []) {
            incoming.set(next, incoming.get(next)! - 1);
            if (incoming.get(next) === 0) { ready.push(byId.get(next)!); ready.sort(compare); }
        }
    }
    const cyclic = ordered.length !== records.length;
    if (cyclic) {
        const included = new Set(ordered.map(key));
        ordered.push(...records.filter(row => !included.has(key(row))).sort(compare));
    }
    return { records: ordered, cyclic };
}
