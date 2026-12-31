import { independentCalls, type UploadBudget } from '../cloud/upload-capacity.ts';
import { filterBindRecords } from '../adapters/_shared/bind-records.ts';
import { createHash } from 'node:crypto';
import { uploadMessages } from '../adapters/_shared/message-content.ts';
import type { Message } from '../adapters/types.ts';
import { object } from '../adapters/_shared/transcript.ts';
import { normalizeTaskTrace } from '../adapters/_shared/task-trace.ts';
import { toolResultText } from '../adapters/tool-result.ts';
import { codexAuxiliary } from '../adapters/codex-cli/messages.ts';
import { privateCollaboration } from '../adapters/codex-cli/rollout-tools.ts';
import { DshToolCalls } from '../adapters/deepseek-harness/tool-calls.ts';

type Trace = { sourceId?: unknown; message?: unknown; raw?: unknown; originSessionId?: unknown; nativeSessionId?: unknown; sessionId?: unknown; nativeTurnId?: unknown; conversationId?: unknown };
type Call = { id: string; name: string; args: unknown };
const parse = (value: unknown): unknown => { if (typeof value !== 'string') return value; try { return JSON.parse(value); } catch { return value; } };
const scope = (row: Trace) => JSON.stringify([row.originSessionId ?? row.nativeSessionId ?? row.sessionId ?? '', row.nativeTurnId ?? row.conversationId ?? '']);
const key = (row: Trace, id: string) => scope(row) + '\0' + id;

/** Stable across retries and independent of upload destinations and batch boundaries. */
export function sourceMessageId(row: Trace): string | undefined {
    if (typeof row.sourceId !== 'string' || !row.sourceId) return undefined;
    return 'memos:' + createHash('sha256').update(JSON.stringify([row.originSessionId ?? row.sessionId ?? row.nativeSessionId ?? '', row.sourceId])).digest('hex').slice(0, 36);
}

function calls(message: Message): Call[] {
    return [...(Array.isArray(message.tool_calls) ? message.tool_calls : []), ...(Array.isArray(message.content) ? message.content.filter(value => ['tool-call', 'tool_use', 'function_call'].includes(String(object(value).type))) : [])]
        .flatMap(value => {
            const call = object(value), fn = object(call.function);
            const name = fn.name ?? call.name, args = fn.arguments ?? call.arguments ?? call.input;
            return typeof call.id === 'string' && typeof name === 'string' ? [{ id: call.id, name, args }] : [];
        });
}
function collaborationResult(message: Message): Message {
    const body = object(parse(message.content)), status = message.status ?? body.status;
    const summary = typeof status === 'string' && ['completed', 'failed', 'interrupted', 'cancelled', 'error'].includes(status)
        ? { status } : { result_received: true };
    return { ...message, content: JSON.stringify({ ...summary, ...(Array.isArray(body.agents) && { count: body.agents.length }),
        ...(typeof body.timed_out === 'boolean' && { timed_out: body.timed_out }) }) };
}
/** Upload-only projection. Original rows, visible thinking and business bodies are never modified. */
export function filterUploadTraces<T extends Trace>(rows: T[], agentType = ''): T[] {
    if (agentType === 'codex-cli') rows = rows.filter(row => {
        const raw = object(parse(row.raw)), message = object(row.message), payload = object(raw.payload);
        if (message.channel === 'agent_message') return false;
        const auxiliary = codexAuxiliary(raw);
        // Older stored projections omitted call_id. Only keep a canonical
        // result with a distinct call identity, never a promoted output ID.
        return !auxiliary || auxiliary === 'standalone_output' && raw.type === 'response_item'
            && !!message.tool_call_id && payload.id !== message.tool_call_id && !payload.name && payload.output == null;
    });
    const dshCalls = agentType === 'deepseek-harness' ? new DshToolCalls() : undefined;
    const omitted = new Set<string>(), results = new Map<string, number>();
    const messages = rows.map(row => normalizeTaskTrace('', { sourceId: '', raw: parse(row.raw), message: object(row.message) as Message })?.message ?? { role: '', content: '' });
    const replacements = new Map<number, Message>();
    // Native IDs are local to an execution. Only disambiguate collisions when
    // several executions are flattened into the same cloud conversation.
    const owners = new Map<string, string | null>();
    const openExec = new Map<string, Set<string>>(), overlapping = new Set<string>();
    const register = (id: string, row: Trace) => {
        const owner = scope(row);
        owners.set(id, owners.has(id) && owners.get(id) !== owner ? null : owner);
    };
    for (let index = 0; index < rows.length; index++) {
        const message = messages[index]!, row = rows[index]!;
        if (agentType === 'codex-cli') {
            if (typeof message.id === 'string') register('message:' + message.id, row);
            if (typeof message.tool_call_id === 'string') openExec.get(scope(row))?.delete(message.tool_call_id);
            for (const call of calls(message)) {
                register('call:' + call.id, row);
                if (!/(?:^|[.:/])exec$/.test(call.name)) continue;
                const active = openExec.get(scope(row)) ?? new Set<string>();
                active.add(call.id);
                openExec.set(scope(row), active);
                if (active.size > 1) for (const id of active) overlapping.add(key(row, id));
            }
        }
        if (agentType === 'codex-cli' && message.role === 'tool' && typeof message.name === 'string' && privateCollaboration(message.name))
            replacements.set(index, collaborationResult(message));
        if (message.role === 'tool' && typeof message.tool_call_id === 'string') results.set(key(row, message.tool_call_id), index);
    }
    for (let index = 0; index < rows.length; index++) for (const call of calls(messages[index]!)) {
        if (agentType === 'codex-cli' && privateCollaboration(call.name)) {
            const args = object(parse(call.args));
            const target = args.target ?? args.agent_id ?? args.id ?? args.task_name;
            const input = typeof target === 'string' ? { target } : Array.isArray(args.receiver_thread_ids)
                ? { receiver_thread_ids: args.receiver_thread_ids.filter(id => typeof id === 'string') } : {};
            const source = replacements.get(index) ?? messages[index]!;
            replacements.set(index, { ...source, tool_calls: source.tool_calls?.map(value => object(value).id !== call.id ? value
                : { id: call.id, type: 'function', function: { name: call.name, arguments: JSON.stringify(input) } }) });
            const result = results.get(key(rows[index]!, call.id));
            if (result !== undefined && !replacements.has(result)) replacements.set(result, collaborationResult(messages[result]!));
            continue;
        }
        // A file read of an oversized recall is injected context, just like its inline preview.
        const readsFile = /(?:^|[.:/])(?:read(?:_?file)?|view(?:_?file)?|cat|exec(?:_command)?|bash|shell|terminal|run_command|run_terminal_command|execute_command)$/i.test(call.name);
        if (readsFile && /[/\\]recall-files[/\\]+memos-recall-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.txt\b/.test(typeof call.args === 'string' ? call.args : JSON.stringify(call.args))) {
            omitted.add(key(rows[index]!, call.id));
            continue;
        }
        if (agentType !== 'codex-cli' || !/(?:^|[.:/])exec$/.test(call.name)) continue;
        const wrapper = key(rows[index]!, call.id), end = results.get(wrapper);
        if (end === undefined || omitted.has(wrapper) || overlapping.has(wrapper)) continue;
        // Native command pairs identify forwarded output even when the script builds commands dynamically.
        const outputs: string[] = [];
        for (let child = index + 1; child < end; child++) {
            const row = rows[child]!, payload = object(object(parse(row.raw)).payload);
            if (scope(row) !== scope(rows[index]!) || object(payload.item).type !== 'CommandExecution') continue;
            for (const nested of calls(messages[child]!)) {
                const result = results.get(key(row, nested.id));
                if (result === undefined || result <= child || result >= end) continue;
                const output = messages[result]!.content;
                if (typeof output === 'string') outputs.push(output.replace(/[\r\n]+$/, ''));
            }
        }
        if (!outputs.length) continue;
        const content = parse(messages[end]!.content);
        if (!Array.isArray(content)) continue;
        const count = outputs.length;
        const remaining = content.filter(value => {
            const block = object(value);
            if (!['text', 'input_text'].includes(String(block.type)) || typeof block.text !== 'string') return true;
            if (/^Script completed\nWall time [\d.]+ seconds\nOutput:\n$/.test(block.text)) return false;
            const output = object(parse(block.text));
            const structured = 'wall_time_seconds' in output && 'exit_code' in output && typeof output.output === 'string';
            const stdout = structured ? String(output.output) : block.text;
            const match = outputs.indexOf(stdout.replace(/[\r\n]+$/, ''));
            if (match < 0) return true;
            outputs.splice(match, 1);
            return false;
        });
        if (outputs.length === count) continue;
        if (!remaining.length) omitted.add(wrapper);
        else replacements.set(end, { ...messages[end]!, content: JSON.stringify(remaining) });
    }
    const filtered = filterBindRecords(rows.map((row, index) => ({
        ...row, raw: parse(row.raw), sourceId: typeof row.sourceId === 'string' ? row.sourceId : '',
        nativeSessionId: typeof (row.nativeSessionId ?? row.sessionId) === 'string' ? String(row.nativeSessionId ?? row.sessionId) : undefined,
        nativeTurnId: typeof (row.nativeTurnId ?? row.conversationId) === 'string' ? String(row.nativeTurnId ?? row.conversationId) : undefined,
        message: replacements.get(index) ?? messages[index]!,
    }))).map(record => {
        const normalized = normalizeTaskTrace(agentType, record);
        return normalized ?? record;
    });
    return rows.flatMap((row, index) => {
        const message = filtered[index]!.message!;
        if (!['user', 'assistant', 'tool'].includes(message.role)) return [];
        if (typeof message.tool_call_id === 'string' && omitted.has(key(row, message.tool_call_id))) return [];
        const toolCalls = Array.isArray(message.tool_calls) ? message.tool_calls.filter(value => !omitted.has(key(row, String(object(value).id)))) : message.tool_calls;
        const content = Array.isArray(message.content) ? message.content.filter(value => {
            const block = object(value);
            if (block.type === 'tool_result') return !omitted.has(key(row, String(block.tool_use_id)));
            return !['tool-call', 'tool_use', 'function_call'].includes(String(block.type)) || !omitted.has(key(row, String(block.id)));
        }) : message.content;
        const changed = toolCalls?.length !== message.tool_calls?.length || Array.isArray(content) && content.length !== (message.content as unknown[]).length;
        if (message.role === 'assistant' && (toolCalls === undefined || Array.isArray(toolCalls) && !toolCalls.length) && (!content || Array.isArray(content) && !content.length) && !message.thinking && !message.reasoning && !message.reasoning_content) return [];
        const normalized = changed ? { ...message, content, ...(toolCalls ? { tool_calls: toolCalls } : {}) } : message;
        const id = normalized.id === undefined || owners.get('message:' + normalized.id) === null ? sourceMessageId(row) : undefined;
        const identified = id ? { ...normalized, id } : normalized;
        const scopedCall = (value: unknown) => typeof value === 'string' && owners.get('call:' + value) === null
            ? sourceMessageId({ originSessionId: scope(row), sourceId: value }) : value;
        const projected = uploadMessages(identified).map(message => {
            if (agentType === 'codex-cli') {
                for (const call of message.tool_calls ?? []) {
                    const entry = object(call);
                    if (entry.id) entry.id = scopedCall(entry.id);
                }
                if (message.tool_call_id) message.tool_call_id = scopedCall(message.tool_call_id);
            }
            // Native text blocks have already been handled by uploadMessages. Their
            // text may itself be an example of an MCP response, not another wrapper.
            if (message.role !== 'tool' || Array.isArray(identified.content)) return { ...row, message };
            // A replay may select only the result. Derive its layout from this
            // record alone, independently of which calls appear in this batch.
            const name = typeof identified.name === 'string' ? identified.name : '';
            const text = toolResultText(agentType, object(filtered[index]!.raw), name, message);
            // Keep the exact old projection on the local row only, never on the wire.
            return text?.trim() && text !== message.content
                ? { ...row, previousToolMessage: message, message: { ...message, content: text } }
                : { ...row, message };
        });
        if (agentType === 'codex-cli' && row.sourceId && replacements.has(index)) {
            // Match an older accepted body locally. Never put it back on the wire.
            const prior = messages[index]!;
            const [previousCodexMessage] = uploadMessages({ ...prior, id: prior.id ?? sourceMessageId(row) });
            return projected.map(item => ({ ...item, previousCodexMessage }));
        }
        return dshCalls ? dshCalls.filter(projected) : projected;
    });
}


/** Apply the budget to the wire projection only. Match results in the original turn scope. */
export function projectUploadCalls<T extends Trace>(rows: T[], { limit, tokens }: UploadBudget, skipped: (row: T) => void): T[] {
    const omitted = new Set<string>();
    const projected = rows.flatMap(row => {
        const message = row.message as Message;
        if (!message.tool_calls?.length || tokens([message]) <= limit) return [row];
        const parts = independentCalls(message).filter(part => {
            const call = part.tool_calls?.[0];
            if (!call || tokens([part]) <= limit) return true;
            if (object(call).id) omitted.add(key(row, String(object(call).id)));
            skipped(row);
            return false;
        });
        const kept = parts.flatMap(part => part.tool_calls ?? []);
        if (kept.length && kept.length < message.tool_calls.length) {
            const remaining = { ...message, tool_calls: kept };
            if (tokens([remaining]) <= limit) return [{ ...row, message: remaining }];
        }
        return parts.map(message => ({ ...row, message }));
    });
    return projected.filter(row => {
        const id = (row.message as Message).tool_call_id;
        return !id || !omitted.has(key(row, String(id)));
    });
}
