import { isDeepStrictEqual } from 'node:util';
import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { open } from 'node:fs/promises';
import type { Message } from '../types.ts';
import { withoutReasoning, reasoningTypes } from '../_shared/reasoning.ts';
import { stripImages } from '../_shared/image-content.ts';
import { collaborationAction, completedTool, displayEvidence, legacyItem, privateCollaboration, toolSearchSummary } from './rollout-tools.ts';
import { normalizeCodexContent, codexRecordRaw, isEnvironmentExample } from './content-normalizer.ts';
import { filterBindRecords } from '../_shared/bind-records.ts';
import { codexAuxiliary, codexMetadata } from './messages.ts';
import { isoTime } from '../_shared/transcript.ts';
import { codexReaderVersion, type CodexExpectedChild, type CodexParserState, type CodexReaderState, type CodexRecord, type CodexSnapshot, type CodexSourceKind, type CodexTurn } from './types.ts';

const object = (value: unknown): Record<string, any> => value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, any> : {};
const text = (value: unknown): string | undefined => typeof value === 'string' && value ? value : undefined;
const digest = (value: string | Buffer) => createHash('sha256').update(value).digest('hex');
const backgroundKinds = new Set(['codex-auto-review', 'next_user_message', 'next-user-message', 'suggest_next_user_message', 'composer_prediction', 'composer-prediction', 'title_generation', 'title-generation', 'prompt_suggestion', 'prompt-suggestion']);
const controlItems = new Set(['configuration_update', 'additional_tools', 'compaction', 'compaction_summary', 'context_compaction', 'ContextCompaction', 'HookPrompt', 'Plan', 'EnteredReviewMode', 'ExitedReviewMode']);
const controlEvents = new Set(['token_count', 'thread_settings_applied', 'thread_goal_updated', 'context_compacted', 'entered_review_mode', 'exited_review_mode', 'agent_reasoning', 'agent_reasoning_raw_content', 'agent_message_delta', 'agent_reasoning_delta', 'agent_reasoning_raw_content_delta', 'item_started']);

function initialState(sourcePath = ''): CodexParserState {
    return { snapshot: { nativeSessionId: '', cwd: '', sourceKind: 'unknown', sourcePath, turns: [], gaps: [] }, pending: [], lineNumber: 0 };
}
/** Filter the in-memory copy when resuming an older reader. Keep its offsets and
 * native ordinals so the next append does not replay already accepted turns. */
export function filterRecoveredReasoning(parser: CodexParserState) {
    for (const turn of parser.snapshot.turns) {
        turn.records = turn.records.flatMap(record => {
            const message = withoutReasoning(record.message);
            if (message === record.message) return [record];
            if (!nonempty(message.content) && !message.tool_calls?.length) return [];
            return [{ ...record, message, raw: codexRecordRaw(record.raw, message) }];
        });
    }
    parser.pending = parser.pending.filter(entry => {
        const raw = object(entry.raw), payload = object(raw.payload);
        const item = payload.type === 'item_completed' ? object(payload.item) : payload;
        if (reasoningTypes.has(String(item.type))) return false;
        if (item.role !== 'assistant' && !['AgentMessage', 'agent_message'].includes(item.type)) return true;
        const content = item.type === 'agent_message' ? item.message : item.content;
        const message = withoutReasoning({ ...item, role: 'assistant', content });
        if (!nonempty(message.content) && !message.tool_calls?.length) return false;
        entry.raw = { ...codexRecordRaw(raw, message), timestamp: raw.timestamp };
        return true;
    });
}
// Late events can revise turn ownership, child status and message timestamps.
// Raw payloads, message content and tool calls are only read or replaced on append.
function copyForAppend(parser: CodexParserState): CodexParserState {
    const { snapshot } = parser;
    return {
        ...parser, pending: structuredClone(parser.pending),
        snapshot: {
            ...snapshot, gaps: [...snapshot.gaps], ...(snapshot.warnings && { warnings: [...snapshot.warnings] }),
            turns: snapshot.turns.map(turn => ({
                ...turn, gaps: [...turn.gaps],
                ...(turn.displays && { displays: turn.displays.map(display => ({ ...display })) }),
                expectedChildren: turn.expectedChildren.map(child => ({ ...child })),
                records: turn.records.map(record => ({ ...record, message: { ...record.message } })),
            })),
        },
    };
}
function addGap(state: CodexParserState, reason: string, turn?: CodexTurn): void {
    const gaps = turn?.gaps ?? state.snapshot.gaps;
    if (!gaps.includes(reason)) gaps.push(reason);
}
function sourceKind(payload: Record<string, any>): CodexSourceKind {
    const source = object(payload.source), subagent = object(source.subagent), spawn = object(subagent.thread_spawn);
    if (subagent.other === 'guardian') return 'background';
    if ([payload.purpose, payload.request_kind, payload.model, payload.thread_source, payload.source, source.kind, source.purpose].some(kind => backgroundKinds.has(String(kind)))) return 'background';
    if (payload.parent_thread_id || spawn.parent_thread_id || payload.agent_path && payload.agent_path !== '/root' || source.subagent) return 'subagent';
    if (['cli', 'vscode', 'exec', 'app-server', 'app_server', 'desktop', 'user'].includes(String(payload.source)) || ['user', 'interactive'].includes(String(source.kind))) return 'user';
    return 'unknown';
}
function findTurn(state: CodexParserState, id?: string): CodexTurn | undefined {
    return id ? state.snapshot.turns.find(turn => turn.nativeTurnId === id) : undefined;
}
function ensureTurn(state: CodexParserState, id: string, payload: Record<string, any>, timestamp?: string): CodexTurn {
    const attribution = object(payload.turn_attribution);
    let turn = findTurn(state, id);
    if (!turn) {
        turn = { nativeTurnId: id, rootTurnId: text(payload.root_turn_id) ?? text(attribution.root_turn_id) ?? id,
            parentTurnId: text(payload.parent_turn_id) ?? text(attribution.parent_turn_id), startedAt: isoTime(payload.started_at) ?? timestamp,
            status: 'running', records: [], expectedChildren: [], gaps: [] };
        state.snapshot.turns.push(turn);
    } else {
        const rootId = text(payload.root_turn_id) ?? text(attribution.root_turn_id);
        if (rootId) turn.rootTurnId = rootId;
        const parentId = text(payload.parent_turn_id) ?? text(attribution.parent_turn_id);
        if (parentId) turn.parentTurnId = parentId;
        turn.startedAt ??= isoTime(payload.started_at) ?? timestamp;
    }
    if (backgroundKinds.has(String(payload.model)) || backgroundKinds.has(String(payload.purpose))) turn.sourceKind = 'background';
    for (const record of turn.records) record.rootTurnId = turn.rootTurnId;
    return turn;
}
function nonempty(value: unknown): boolean { return Array.isArray(value) ? value.length > 0 : typeof value === 'string' ? value.length > 0 : value != null; }
function comparisonContent(value: unknown): string {
    if (!Array.isArray(value)) return JSON.stringify(typeof value === 'string' ? [{ type: 'text', text: value }] : value);
    return JSON.stringify(value.map(part => {
        const item = object(part);
        return ['text', 'input_text', 'output_text'].includes(String(item.type)) ? { type: 'text', text: item.text } : item;
    }));
}
function toolMessage(name: string, callId: string | undefined, args: unknown): Message {
    return { role: 'assistant', content: '', tool_calls: [{ ...(callId && { id: callId }), type: 'function', function: { name, arguments: typeof args === 'string' ? args : JSON.stringify(args) } }] };
}
function toolResult(callId: string | undefined, result: unknown, extra: Record<string, unknown> = {}): Message {
    return { role: 'tool', ...(callId && { tool_call_id: callId }), content: typeof result === 'string' ? result : JSON.stringify(result === undefined ? '' : result), ...extra };
}
function toolName(message: Message): string {
    return object(object(message.tool_calls?.[0]).function).name ?? '';
}
function failedTool(message: Message): boolean {
    return message.isError === true || message.success === false || ['failed', 'error', 'cancelled', 'interrupted'].includes(String(message.status))
        || Number.isInteger(message.exit_code) && message.exit_code !== 0;
}
function jsonValue(value: unknown): unknown {
    if (typeof value !== 'string') return value;
    try { return JSON.parse(value); } catch { return undefined; }
}
function warn(state: CodexParserState, reason: string) {
    const warnings = state.snapshot.warnings ??= [];
    if (!warnings.includes(reason)) warnings.push(reason);
}
export function matchesCodexChild(expected: CodexExpectedChild, source: { nativeSessionId: string; agentPath?: string }, startedAt?: string) {
    const matches = expected.agentId ? expected.agentId === source.nativeSessionId : !!expected.agentPath && expected.agentPath === source.agentPath;
    return matches && (expected.kind !== 'followup' || !expected.dispatchedAt || !!startedAt && startedAt >= expected.dispatchedAt);
}
function childPath(state: CodexParserState, name?: string): string | undefined {
    if (!name) return undefined;
    return name.startsWith('/') ? name : `${state.snapshot.agentPath ?? '/root'}/${name}`;
}
function registerChild(state: CodexParserState, turn: CodexTurn, name: string, callId: string, input: unknown, dispatchedAt: string | undefined, ordinal: number): void {
    const action = collaborationAction(name);
    if (!['spawn_agent', 'followup_task', 'send_input'].includes(action)) return;
    const args = object(jsonValue(input) ?? input);
    // send_input without a turn-start guarantee remains an observed message, not an invented execution.
    if (action === 'send_input' && args.interrupt !== true) return;
    const existing = turn.expectedChildren.find(child => child.callId === callId);
    if (existing) {
        existing.kind = action === 'spawn_agent' ? 'spawn' : 'followup';
        if (dispatchedAt && (!existing.dispatchedAt || dispatchedAt < existing.dispatchedAt)) {
            existing.dispatchedAt = dispatchedAt;
            existing.sourceOrdinal = ordinal;
        }
        return;
    }
    // A follow-up may just deliver a message to an already running agent.
    // Only a native start activity creates an execution dependency.
    if (action === 'followup_task') return;
    const target = text(args.target) ?? text(args.id) ?? text(args.agent_id);
    turn.expectedChildren.push({ callId, kind: action === 'spawn_agent' ? 'spawn' : 'followup',
        agentPath: action === 'spawn_agent' ? childPath(state, text(args.task_name)) : target?.includes('/') ? childPath(state, target) : undefined,
        agentId: action !== 'spawn_agent' && target && !target.includes('/') ? target : undefined,
        status: 'pending', dispatchedAt, sourceOrdinal: ordinal });
}
function updateChildResult(turn: CodexTurn, callId: string, output: unknown): void {
    const child = turn.expectedChildren.find(item => item.callId === callId);
    if (!child) return;
    const result = object(jsonValue(output) ?? output);
    const path = text(result.task_name) ?? text(result.agent_path);
    const agentId = text(result.agent_id) ?? text(result.thread_id) ?? text(result.id);
    if (path?.startsWith('/')) child.agentPath = path;
    if (agentId) child.agentId = agentId;
    if (result.error || result.success === false || ['failed', 'interrupted'].includes(result.status) || typeof output === 'string' && /^aborted(?: before dispatch)?$/i.test(output.trim())) child.status = 'failed';
    else if (child.status !== 'failed' && (child.agentId || child.agentPath)) child.status = 'started';
}

function appendRecord(state: CodexParserState, turn: CodexTurn, raw: unknown, payload: Record<string, any>, message: Message, ordinal: number, chatTime: string | undefined, kind: string, eventIdentity?: string): void {
    message = codexMetadata(chatTime ? { ...message, chat_time: chatTime } : message, raw);
    message = stripImages(message);
    raw = codexRecordRaw(raw, message);
    const nativeId = eventIdentity ?? text(payload.id);
    const sourceId = `codex:${state.snapshot.nativeSessionId}:${turn.nativeTurnId}:${kind}:${nativeId ?? `ordinal:${ordinal}`}`;
    if (kind === 'tool-call' && nativeId && (object(raw).type === 'response_item' || payload.type === 'CollabAgentToolCall')) {
        const activityId = `codex:${state.snapshot.nativeSessionId}:${turn.nativeTurnId}:agent-activity:${nativeId}`;
        turn.records = turn.records.filter(record => record.sourceId !== activityId);
    }
    const existing = turn.records.find(record => record.sourceId === sourceId);
    if (message.role === 'user') {
        const previous = existing ?? turn.records.at(-1);
        const oldRaw = object(previous?.raw), oldPayload = object(oldRaw.payload);
        const oldIsMirror = oldRaw.type === 'event_msg' && (oldPayload.type === 'user_message' || object(oldPayload.item).type === 'UserMessage');
        const currentRaw = object(raw), currentPayload = object(currentRaw.payload);
        const isMirror = currentRaw.type === 'event_msg' && (currentPayload.type === 'user_message' || object(currentPayload.item).type === 'UserMessage');
        if (previous?.message.role === 'user' && oldIsMirror !== isMirror && (existing || ordinal === previous.sourceOrdinal + 1)
            && comparisonContent(previous.message.content) === comparisonContent(message.content)) {
            if (!isMirror) {
                previous.raw = raw;
                if (!message.chat_time && previous.message.chat_time) message.chat_time = previous.message.chat_time;
                previous.message = message;
            } else if (!previous.message.chat_time && message.chat_time) previous.message.chat_time = message.chat_time;
            // A matching typed user event can disambiguate a pasted XML example.
            // It cannot grant user provenance to unrelated blocks in the same item.
            if (isEnvironmentExample(message.content)) object(previous.raw).codexInputChecked = true;
            return;
        }
    }
    if (existing) {
        // Keep native arguments/output and clocks. A completion may be the only
        // source of a status, artifact reference or search query, in either order.
        if (kind === 'tool-call' || kind === 'tool-result') {
            // Recovery cannot silently overwrite a native call, or borrow its other half.
            const recovered = (source: unknown, at: number) => object(source).type === 'event_msg'
                && turn.displays?.some(d => d.ordinal === at && d.id === nativeId && d.type === 'Extension');
            const prior = recovered(existing.raw, existing.sourceOrdinal), incoming = recovered(raw, ordinal);
            if (prior || incoming) {
                const before = existing.message;
                if (failedTool(before) !== failedTool(message) || !isDeepStrictEqual(before.tool_calls, message.tool_calls) || before.content !== message.content
                    || ['status', 'success', 'isError', 'exit_code'].some(key =>
                        before[key] != null && message[key] != null && before[key] !== message[key])) {
                    addGap(state, `tool_conflict:${ordinal}`, turn);
                }
                if (prior && !incoming) Object.assign(existing, { raw, message, sourceOrdinal: ordinal });
                return;
            }
            const previous = object(existing.raw), next = object(raw);
            // exec streams multiple updates for one custom call. Distinct
            // output IDs revise its result, a repeated ID must agree.
            const update = next.payload?.type === 'custom_tool_call_output' && previous.payload?.type === next.payload.type
                && previous.payload.id && next.payload.id && previous.payload.id !== next.payload.id;
            if (!update && previous.type === 'response_item' && next.type === 'response_item'
                && /^(function|custom_tool)_call(_output)?$/.test(next.payload.type)
                && (previous.payload.type !== next.payload.type || existing.message.content !== message.content
                    || !isDeepStrictEqual(existing.message.tool_calls, message.tool_calls) || failedTool(existing.message) !== failedTool(message))) {
                addGap(state, `tool_conflict:${ordinal}`, turn);
                return;
            }
            if (previous.payload?.item?.type === 'CollabAgentToolCall' || next.payload?.item?.type === 'CollabAgentToolCall') {
                const before = existing.message;
                if (kind === 'tool-call' && collaborationAction(toolName(before)) !== collaborationAction(toolName(message))
                    || before.status && message.status && before.status !== 'in_progress' && message.status !== 'in_progress' && before.status !== message.status) {
                    addGap(state, `tool_conflict:${ordinal}`, turn);
                    return;
                }
            }
            const rank = (value: unknown, body: Message) => {
                // A failure without output contributes status, never replaces details or their clock.
                if (kind === 'tool-result' && body.status === 'failed' && body.content === '') return -1;
                return object(value).type === 'response_item' ? 2 : object(object(value).payload).type === 'item_completed' ? 1 : 0;
            };
            const replace = rank(raw, message) >= rank(existing.raw, existing.message);
            const primary = replace ? message : existing.message, secondary = replace ? existing.message : message;
            const merged = { ...secondary, ...primary };
            const original = replace ? raw : existing.raw;
            if (object(original).payload?.type === 'image_generation_call' && kind === 'tool-result') {
                merged.content = JSON.stringify({ ...object(jsonValue(primary.content)), ...object(jsonValue(secondary.content)) });
            }
            if (object(original).payload?.type === 'web_search_call' && kind === 'tool-call') {
                const args = (value: Message) => object(jsonValue(object(object(value.tool_calls?.[0]).function).arguments));
                merged.tool_calls = toolMessage('web_search', nativeId, { ...args(secondary), ...args(primary) }).tool_calls;
            }
            existing.message = merged;
            existing.raw = codexRecordRaw(original, merged);
            return;
        }
        // response_item is authoritative; completed item mirrors may omit phase/content details.
        if (object(raw).type === 'response_item' || object(existing.raw).type !== 'response_item') {
            existing.raw = raw;
            if (!message.chat_time && existing.message.chat_time) message.chat_time = existing.message.chat_time;
            existing.message = message;
        }
        if (!existing.message.chat_time && message.chat_time) existing.message.chat_time = message.chat_time;
        return;
    }
    turn.records.push({ sourceId, raw, message, nativeTurnId: turn.nativeTurnId, rootTurnId: turn.rootTurnId,
        sourceOrdinal: ordinal, originSessionId: state.snapshot.nativeSessionId, agentPath: state.snapshot.agentPath });
}

function messageTime(item: Record<string, any>): string | undefined {
    return isoTime(item.chat_time) ?? isoTime(object(item.internal_chat_message_metadata_passthrough).create_time) ?? isoTime(item.timestamp);
}
function parseItem(state: CodexParserState, raw: Record<string, any>, payload: Record<string, any>, turn: CodexTurn, ordinal: number): void {
    const type = String(payload.type ?? '');
    const timestamp = messageTime(payload) ?? isoTime(payload.occurred_at_ms) ?? isoTime(raw.timestamp);
    if (controlItems.has(type)) return;
    if (type === 'message' || type === 'UserMessage' || type === 'AgentMessage') {
        const role = type === 'UserMessage' ? 'user' : type === 'AgentMessage' ? 'assistant' : payload.role;
        if (role !== 'user' && role !== 'assistant') return;
        const content = payload.content;
        if (!nonempty(content)) return;
        appendRecord(state, turn, raw, payload, { role, content, ...(payload.phase ? { phase: payload.phase } : {}), ...(payload.channel ? { channel: payload.channel } : {}) }, ordinal, timestamp, 'message');
        return;
    }
    if (type === 'agent_message') {
        const normalized = normalizeCodexContent({ ...payload, role: 'assistant' });
        const content = withoutReasoning({ role: 'assistant', content: normalized.content }, payload).content;
        if (nonempty(content)) appendRecord(state, turn, raw, payload, { role: 'assistant', channel: 'agent_message', content, agent_author: payload.author, agent_recipient: payload.recipient }, ordinal, timestamp, 'agent-message');
        return;
    }
    if (raw.type === 'response_item' && (type === 'tool_search_call' || type === 'tool_search_output')) {
        // call_id is optional. The item ID/ordinal identifies this row only.
        const callId = text(payload.call_id);
        const isCall = type === 'tool_search_call';
        const message = isCall ? toolMessage('tool_search', callId, payload.arguments) : toolResult(callId, toolSearchSummary(payload));
        message.execution = payload.execution;
        if (payload.status) message.status = payload.status;
        appendRecord(state, turn, raw, payload, message, ordinal, timestamp, isCall ? 'tool-call' : 'tool-result', callId);
        return;
    }
    if (raw.type === 'response_item' && ['function_call', 'custom_tool_call', 'local_shell_call', 'computer_call', 'mcp_call'].includes(type)) {
        const callId = text(payload.call_id) ?? text(payload.id);
        if (!callId?.trim()) { addGap(state, `tool_identity_missing:${ordinal}`, turn); return; }
        const namespace = text(payload.namespace);
        const name = text(payload.name) ? namespace ? `${namespace}.${payload.name}` : payload.name : type.replace(/_call$/, '');
        const input = payload.arguments !== undefined ? payload.arguments : payload.input !== undefined ? payload.input : payload.action;
        appendRecord(state, turn, raw, payload, toolMessage(name, callId, input), ordinal, timestamp, 'tool-call', callId);
        registerChild(state, turn, name, callId, input, timestamp, ordinal);
        const output = type === 'mcp_call'
            ? payload.output ?? payload.result ?? payload.error ?? (payload.status === 'failed' ? '' : undefined)
            : payload.output !== undefined ? payload.output : payload.result !== undefined ? payload.result : payload.error;
        if (output !== undefined) appendRecord(state, turn, raw, payload, toolResult(callId, output, payload.status ? { status: payload.status } : {}), ordinal, timestamp, 'tool-result', callId);
        return;
    }
    if (raw.type === 'response_item' && ['function_call_output', 'custom_tool_call_output', 'computer_call_output', 'local_shell_call_output'].includes(type)) {
        const callId = text(payload.call_id) ?? (type !== 'function_call_output' ? text(payload.id) : undefined);
        if (!callId?.trim()) { addGap(state, `tool_identity_missing:${ordinal}`, turn); return; }
        appendRecord(state, turn, raw, payload, toolResult(callId, payload.output !== undefined ? payload.output : payload.result, payload.status ? { status: payload.status } : {}), ordinal, timestamp, 'tool-result', callId);
        updateChildResult(turn, callId, payload.output !== undefined ? payload.output : payload.result);
        return;
    }
    if (raw.type === 'event_msg' && type === 'SubAgentActivity') {
        const callId = text(payload.id);
        if (!callId) { addGap(state, `child_identity_missing:${ordinal}`, turn); return; }
        const kind = String(payload.kind ?? '').toLowerCase();
        const invocation = turn.records.find(r => object(r.message.tool_calls?.[0]).id === callId);
        const followup = invocation && collaborationAction(toolName(invocation.message)) === 'followup_task';
        const existing = turn.expectedChildren.find(child => child.callId === callId);
        if (existing) {
            existing.agentId = text(payload.agent_thread_id) ?? existing.agentId;
            existing.agentPath = text(payload.agent_path) ?? existing.agentPath;
            if (kind === 'started') existing.status = 'started';
        } else if (/spawn|follow|send|resume/.test(kind) || kind === 'started') {
            turn.expectedChildren.push({ callId, agentId: text(payload.agent_thread_id), agentPath: text(payload.agent_path), kind: !followup && (/spawn/.test(kind) || kind === 'started') ? 'spawn' : 'followup', status: 'started', dispatchedAt: timestamp, sourceOrdinal: ordinal });
        }
        if (invocation) return;
        if (!/spawn|follow|send|resume/.test(kind)) {
            appendRecord(state, turn, raw, payload, { role: 'assistant', channel: 'agent_event', content: [{ type: 'text', text: `Subagent ${payload.agent_path ?? payload.agent_thread_id ?? ''}: ${payload.kind ?? 'activity'}` }], agent_author: payload.agent_path, agent_event: payload.kind }, ordinal, timestamp, 'agent-activity', callId);
            return;
        }
        // A call already recorded in response_item remains a single invocation.
        appendRecord(state, turn, raw, payload, toolMessage(`subagent.${payload.kind ?? 'activity'}`, callId, { agent_id: payload.agent_thread_id, agent_path: payload.agent_path }), ordinal, timestamp, 'tool-call', callId);
        return;
    }
    const envelope = object(raw.payload);
    const startedAt = isoTime(envelope.started_at_ms) ?? timestamp;
    const completedAt = isoTime(envelope.completed_at_ms) ?? timestamp;
    let tool = completedTool(payload, raw.type === 'response_item');
    let callId = text(payload.id);
    if (!tool) {
        const gap = `unknown_response:${type || 'missing_type'}:${ordinal}`;
        const display = raw.type === 'event_msg' && envelope.type === 'item_completed' ? displayEvidence(payload) : undefined;
        if (!display || display.tool && (!startedAt || !completedAt || startedAt > completedAt)) {
            addGap(state, gap, turn);
            return;
        }
        callId = display.id;
        (turn.displays ??= []).push({ id: callId, type, ordinal, level: display.tool ? 'L1' : 'L3' });
        if (!display.tool) { addGap(state, gap, turn); return; }
        tool = display.tool;
    }
    if (!callId?.trim()) { addGap(state, `tool_identity_missing:${ordinal}`, turn); return; }
    const call = toolMessage(tool.name, callId, tool.input);
    if (payload.status && (tool.output === undefined || type === 'CollabAgentToolCall')) call.status = payload.status;
    appendRecord(state, turn, raw, payload, call, ordinal, startedAt, 'tool-call', callId);
    if (type === 'CollabAgentToolCall' && ['spawn_agent', 'followup_task'].includes(payload.tool)) {
        registerChild(state, turn, tool.name, callId, tool.input, startedAt, ordinal);
        const receivers = payload.receiver_thread_ids;
        updateChildResult(turn, callId, { status: payload.status, agent_id: Array.isArray(receivers) && receivers.length === 1 ? receivers[0] : undefined });
    }
    if (tool.output != null || payload.status === 'failed') {
        const result = toolResult(callId, tool.output ?? '');
        for (const key of ['status', 'exit_code', 'success', 'isError']) if (payload[key] !== undefined) result[key] = payload[key];
        appendRecord(state, turn, raw, payload, result, ordinal, completedAt, 'tool-result', callId);
    }
}

// Rebuild both sides from this turn on each append. Never fill a missing
// native half from a display, another turn, or the position of the next row.
function resolveTools(turn: CodexTurn): void {
    if (!turn.displays && turn.status !== 'completed') return;
    const calls = new Map<string, CodexRecord>(), results = new Map<string, CodexRecord>();
    for (const record of turn.records) {
        const call = text(object(record.message.tool_calls?.[0]).id), result = text(record.message.tool_call_id);
        if (call) calls.set(call, record);
        if (result) results.set(result, record);
    }
    const native = (record?: CodexRecord) => {
        const raw = object(record?.raw);
        return raw.type === 'response_item' ? object(raw.payload) : undefined;
    };
    const gaps = new Set(turn.gaps.filter(reason => !reason.startsWith('unresolved_tool_pair:')));
    for (const display of turn.displays ?? []) {
        const { id, type, ordinal } = display;
        const gap = `unknown_response:${type}:${ordinal}`;
        const call = native(calls.get(id)), result = native(results.get(id));
        if (call?.call_id === id && text(call.name) && result?.call_id === id && result.output != null
            && result.type === call.type + '_output' && (call.type === 'function_call' && call.arguments != null
                || call.type === 'custom_tool_call' && call.input != null)) {
            display.level = 'L2';
            gaps.delete(gap);
        } else if (call || result) {
            display.level = 'L3';
            gaps.add(gap);
        }
    }
    if (turn.status === 'completed') {
        for (const [id, call] of calls) {
            const origin = native(call), result = results.get(id);
            const name = toolName(call.message);
            if (result && privateCollaboration(name)) result.message.name = name;
            if ((origin?.type === 'function_call' || origin?.type === 'custom_tool_call')
                && (origin.call_id !== id || !origin.name || !native(result)))
                gaps.add(`unresolved_tool_pair:${call.sourceOrdinal}`);
        }
        for (const [id, result] of results) {
            const output = native(result);
            if (output?.type !== 'function_call_output' && output?.type !== 'custom_tool_call_output') continue;
            const call = calls.get(id), origin = native(call);
            const shell = origin?.type === 'local_shell_call' && output.type === 'function_call_output' && origin.call_id === id;
            if (!call || origin && !shell && output.type !== origin.type + '_output'
                || output.output == null && output.result == null && !failedTool(result.message))
                gaps.add(`unresolved_tool_pair:${result.sourceOrdinal}`);
        }
    }
    turn.gaps = [...gaps];
}

function flushPending(state: CodexParserState): void {
    for (const record of state.pending.splice(0)) consume(state, record.raw, record.ordinal);
}
function consume(state: CodexParserState, value: unknown, ordinal: number): void {
    const raw = object(value), payload = object(raw.payload);
    const timestamp = isoTime(raw.timestamp);
    if (state.snapshot.nativeSessionId && state.historyStartOrdinal !== undefined && typeof raw.ordinal === 'number' && raw.ordinal < state.historyStartOrdinal) return;
    if (raw.type === 'session_meta') {
        const nativeSessionId = text(payload.id) ?? text(payload.session_id);
        if (state.snapshot.nativeSessionId && nativeSessionId && state.snapshot.nativeSessionId !== nativeSessionId) { addGap(state, 'session_identity_conflict'); return; }
        state.snapshot.nativeSessionId = nativeSessionId ?? state.snapshot.nativeSessionId;
        state.snapshot.cwd = text(payload.cwd) ?? state.snapshot.cwd;
        const spawn = object(object(object(payload.source).subagent).thread_spawn);
        state.snapshot.parentNativeSessionId = text(payload.parent_thread_id) ?? text(spawn.parent_thread_id);
        state.snapshot.agentPath = text(payload.agent_path) ?? text(spawn.agent_path);
        state.snapshot.sourceKind = sourceKind(payload);
        state.snapshot.startedAt = isoTime(payload.timestamp) ?? timestamp;
        if (typeof payload.subagent_history_start_ordinal === 'number') state.historyStartOrdinal = payload.subagent_history_start_ordinal;
        return;
    }
    if (state.historyStartOrdinal !== undefined) {
        if (typeof raw.ordinal !== 'number') { addGap(state, `history_ordinal_missing:${ordinal}`); return; }
        if (raw.ordinal < state.historyStartOrdinal) return;
    }
    const attribution = object(payload.turn_attribution), metadata = object(payload.internal_chat_message_metadata_passthrough);
    const explicitTurn = text(payload.turn_id) ?? text(attribution.turn_id) ?? text(metadata.turn_id);
    if (raw.type === 'turn_context' || raw.type === 'event_msg' && ['task_started', 'turn_started'].includes(payload.type)) {
        if (!explicitTurn && raw.type === 'turn_context') return;
        const id = explicitTurn;
        if (!id) { addGap(state, `turn_identity_missing:${ordinal}`); return; }
        const turn = ensureTurn(state, id, payload, timestamp);
        // Child started_at uses whole seconds. The start event orders same-second follow-ups.
        if (state.snapshot.sourceKind === 'subagent' && raw.type === 'event_msg' && timestamp
            && Number.isInteger(payload.started_at) && Math.floor(Date.parse(timestamp) / 1000) === payload.started_at)
            turn.startedAt = timestamp;
        state.activeTurnId = id;
        flushPending(state);
        const firstChatTime = turn.records[0]?.message.chat_time;
        if (firstChatTime && (!turn.startedAt || firstChatTime < turn.startedAt)) turn.startedAt = firstChatTime;
        return;
    }
    if (raw.type === 'event_msg' && ['task_complete', 'task_completed', 'turn_complete', 'turn_aborted', 'task_aborted', 'task_failed'].includes(String(payload.type))) {
        let id = explicitTurn;
        if (!id && payload.type === 'turn_aborted') {
            const active = findTurn(state, state.activeTurnId);
            if (active?.status !== 'running') return warn(state, 'unbound_abort');
            id = active.nativeTurnId;
        }
        if (!id) { addGap(state, `completion_identity_missing:${ordinal}`); return; }
        const turn = ensureTurn(state, id, payload);
        turn.status = payload.type === 'task_failed' || payload.status === 'failed' ? 'failed' : ['turn_aborted', 'task_aborted'].includes(payload.type) ? 'interrupted' : payload.status === 'cancelled' ? 'cancelled' : 'completed';
        turn.completedAt = isoTime(payload.completed_at) ?? timestamp;
        // Keep the last execution identity for late task-local content; a fresh boundary changes it explicitly.
        return;
    }
    if (raw.type === 'event_msg' && payload.type === 'thread_rolled_back') {
        if (!Number.isSafeInteger(payload.num_turns) || payload.num_turns < 0) {
            addGap(state, `invalid_rollback:${ordinal}`, findTurn(state, state.activeTurnId));
            return;
        }
        // Rollback counts instruction boundaries, not execution records. A turn
        // containing only continuation work belongs to the preceding prompt.
        const turns = state.snapshot.turns;
        let remaining = payload.num_turns, cut = turns.length;
        for (let i = turns.length - 1; remaining && i >= 0; i--) {
            if (turns[i].records.some(r => r.message.role === 'user' || r.message.channel === 'agent_message')) {
                cut = i;
                remaining--;
            }
        }
        if (cut < turns.length) {
            turns.splice(cut);
            state.activeTurnId = undefined;
            state.snapshot.rolledBack = true;
        }
        return;
    }
    if (raw.type === 'event_msg' && controlEvents.has(String(payload.type))) return;
    let item = payload;
    if (raw.type === 'event_msg' && payload.type === 'item_completed') item = object(payload.item);
    else if (raw.type === 'event_msg' && payload.type === 'user_message') item = { ...payload, type: 'message', role: 'user', content: payload.message };
    else if (raw.type === 'event_msg' && payload.type === 'agent_message') {
        // The event_msg text is a legacy mirror; response_item provides canonical assistant content.
        item = { ...payload, type: 'message', role: 'assistant', content: payload.message };
    } else if (raw.type !== 'response_item') {
        const legacy = raw.type === 'event_msg' ? legacyItem(payload) : undefined;
        if (!legacy) {
            addGap(state, `unknown_event:${String(raw.type)}:${String(payload.type ?? '')}:${ordinal}`, findTurn(state, explicitTurn ?? state.activeTurnId));
            return;
        }
        item = legacy;
    }
    if (reasoningTypes.has(String(item.type)) || controlItems.has(String(item.type))
        || item.type === 'message' && !['user', 'assistant'].includes(String(item.role))) return;
    const itemMeta = object(item.internal_chat_message_metadata_passthrough);
    const itemTurn = text(item.turn_id) ?? text(itemMeta.turn_id);
    if (itemTurn && explicitTurn && itemTurn !== explicitTurn) {
        addGap(state, `turn_identity_conflict:${ordinal}`, findTurn(state, explicitTurn));
        return;
    }
    const turnId = itemTurn ?? explicitTurn ?? state.activeTurnId;
    if (!turnId) { state.pending.push({ raw, ordinal }); return; }
    const turn = ensureTurn(state, turnId, { ...payload, ...item });
    parseItem(state, raw, item, turn, ordinal);
}
// Codex exec can emit its opening environment as an unmarked user message.
// Only the first input after native developer instructions is a candidate.
// Hold it in the normal pending queue until the same turn confirms its origin.
function initialEnvironment(state: CodexParserState, row: Record<string, any>, payload: Record<string, any>): CodexParserState['initialEnvironment'] {
    const init = state.initialEnvironment;
    if (!init) return;
    if (row.type === 'event_msg' && controlEvents.has(payload.type)) return init;
    if (row.type === 'event_msg' && payload.type === 'task_started' && text(payload.turn_id) && !state.snapshot.turns.length) return init;
    const turn = state.snapshot.turns[0];
    if (!turn || turn.nativeTurnId !== state.activeTurnId || turn.records.length || turn.status !== 'running') return;
    if (payload.turn_id && payload.turn_id !== turn.nativeTurnId) return;
    if (row.type === 'response_item' && payload.type === 'message' && !state.pending.length) {
        const meta = object(payload.internal_chat_message_metadata_passthrough);
        if (payload.role === 'developer' && (!meta.turn_id || meta.turn_id === turn.nativeTurnId)) return { developerTurn: turn.nativeTurnId };
        const part = Array.isArray(payload.content) && payload.content.length === 1 ? payload.content[0] : undefined;
        const body = text(part?.text)?.trim();
        if (payload.role === 'user' && init.developerTurn === turn.nativeTurnId && meta.turn_id === turn.nativeTurnId && text(payload.id)
            && meta.content_item_kinds == null && meta.content_item_metadata == null
            && ![payload, meta, payload.metadata, part].some(value => value?.provenance != null || value?.source != null)
            && part?.type === 'input_text' && body?.startsWith('<environment_context>') && body.endsWith('</environment_context>')) return init;
        return;
    }
    if (!state.pending.length) return;
    if (row.type === 'world_state' && payload.full === true && !init.current_date) {
        const env = object(payload.state?.environments), local = object(env.environments?.local);
        const { current_date, timezone, filesystem } = env;
        if (local.cwd !== state.snapshot.cwd || !text(filesystem)) return;
        const fields = new Map(Object.entries({ cwd: local.cwd, shell: local.shell, current_date, timezone }));
        let body = object(state.pending[0].raw).payload.content[0].text.trim().slice('<environment_context>'.length, -'</environment_context>'.length).trim();
        // Consume each native scalar once. Keep the filesystem subtree opaque.
        while (fields.size) {
            const field = /^<(\w+)>([^<]+)<\/\1>\s*/.exec(body);
            if (!field || fields.get(field[1]) !== field[2].trim()) return;
            fields.delete(field[1]);
            body = body.slice(field[0].length);
        }
        const compact = (value: string) => value.trim().replace(/>\s+</g, '><');
        if (body.startsWith('<filesystem>') && body.endsWith('</filesystem>') && compact(body) === compact(filesystem))
            return { ...init, current_date, timezone };
    }
    if (row.type === 'turn_context' && init.current_date && payload.turn_id === init.developerTurn
        && payload.cwd === state.snapshot.cwd && payload.current_date === init.current_date && payload.timezone === init.timezone)
        state.pending.shift();
}
function consumeLines(state: CodexParserState, content: string): void {
    for (const line of content.split('\n')) {
        if (!line.trim()) continue;
        state.lineNumber++;
        let raw: unknown;
        try { raw = JSON.parse(line); }
        catch { addGap(state, `invalid_json:${state.lineNumber}`, findTurn(state, state.activeTurnId)); }
        const row = object(raw), payload = object(row.payload);
        const auxiliary = codexAuxiliary(row);
        if (auxiliary && row.type !== 'world_state') {
            if (auxiliary !== 'control') warn(state, auxiliary);
            continue;
        }
        if (state.initialEnvironment) {
            state.initialEnvironment = initialEnvironment(state, row, payload);
            if (!state.initialEnvironment) flushPending(state);
        } else if (row.type === 'session_meta' && !state.snapshot.nativeSessionId && !state.snapshot.turns.length && !state.pending.length
            && payload.source === 'exec' && sourceKind(payload) === 'user') {
            state.initialEnvironment = {};
        }
        if (raw === undefined || auxiliary) continue;
        const ordinal = typeof row.ordinal === 'number' ? row.ordinal : state.lineNumber;
        let item = row.type === 'event_msg' && payload.type === 'item_completed' ? object(payload.item)
            : row.type === 'event_msg' && ['user_message', 'agent_message'].includes(String(payload.type))
                ? { ...payload, type: 'message', role: payload.type === 'user_message' ? 'user' : 'assistant', content: payload.message }
                : payload;
        // A completion preceding its turn may be checkpointed in pending.
        // Bare base64 in these wire variants has no data URI prefix.
        if (item.type === 'ImageGeneration' || item.type === 'image_generation_end' ||
            item.type === 'Extension' && item.kind === 'image_gen.generation') {
            delete item.result;
            if (item.image) item.image = { fileId: object(item.image).fileId };
        }
        if (row.type === 'event_msg' && payload.type === 'user_message') {
            const attachments = [
                ...(Array.isArray(payload.local_images) ? payload.local_images.map((path: unknown) => ({ type: 'local_image', path })) : []),
                ...(Array.isArray(payload.images) ? payload.images.map((image: unknown) => typeof image === 'string' ? { type: 'input_image', image_url: image } : image) : []),
            ];
            if (attachments.length) item = { ...item, content: [...(Array.isArray(item.content) ? item.content : [{ type: 'text', text: item.content ?? '' }]), ...attachments] };
        }
        if ((row.type === 'response_item' || row.type === 'event_msg') && ['message', 'UserMessage', 'AgentMessage'].includes(String(item.type))) {
            const role = item.type === 'UserMessage' ? 'user' : item.type === 'AgentMessage' ? 'assistant' : item.role;
            if (role !== 'user' && role !== 'assistant') continue;
            const normalized = normalizeCodexContent({ ...item, role }, true);
            if (role === 'assistant') normalized.content = withoutReasoning({ role, content: normalized.content }, item).content;
            if (normalized.unresolved) {
                const turnId = text(item.turn_id) ?? text(object(item.internal_chat_message_metadata_passthrough).turn_id) ?? text(payload.turn_id) ?? state.activeTurnId;
                addGap(state, `content_unresolved:${ordinal}`, findTurn(state, turnId));
            }
            if (!nonempty(normalized.content)) continue;
            const chatTime = messageTime(item);
            const message = stripImages(codexMetadata({ role, content: normalized.content, ...(chatTime && { chat_time: chatTime }) }, row));
            // A message can wait for its turn boundary. Its source clock is consumed
            // by appendRecord before the clock-free raw projection is checkpointed.
            raw = { ...codexRecordRaw(row, message), timestamp: message.chat_time };
            if (role === 'user' && !normalized.deferred) object(raw).codexInputChecked = true;
            if (state.initialEnvironment && role === 'user') {
                state.pending.push({ raw, ordinal });
                continue;
            }
        }
        consume(state, stripImages(raw), ordinal);
    }
    for (const turn of state.snapshot.turns) {
        turn.records = filterBindRecords(turn.records);
        resolveTools(turn);
    }
}
function snapshotOf(state: CodexParserState, partial = false): CodexSnapshot {
    // Only the containers normalized below need copying. Task bodies remain
    // immutable, so polling must not deep-copy every historical tool result.
    const snapshot = { ...state.snapshot, gaps: [...state.snapshot.gaps], turns: state.snapshot.turns.map(turn => ({
        ...turn, records: [...turn.records], gaps: [...turn.gaps],
    })) };
    if (!snapshot.nativeSessionId) snapshot.gaps.push('session_identity_missing');
    if (!snapshot.cwd) snapshot.gaps.push('workspace_missing');
    if (state.pending.length) snapshot.gaps.push(`unbound_records:${state.pending.length}`);
    if (partial) snapshot.gaps.push('partial_line');
    for (const turn of snapshot.turns) {
        turn.records.sort((a, b) => a.sourceOrdinal - b.sourceOrdinal || a.sourceId.localeCompare(b.sourceId));
        if (turn.records.some(record => !record.message.chat_time)) turn.gaps.push('timestamp_missing');
    }
    snapshot.turns.sort((a, b) => (a.startedAt ?? '').localeCompare(b.startedAt ?? '') || (a.records[0]?.sourceOrdinal ?? 0) - (b.records[0]?.sourceOrdinal ?? 0) || a.nativeTurnId.localeCompare(b.nativeTurnId));
    return snapshot;
}

/** Initialization metadata alone is not a task; execution boundaries and gaps remain evidence. */
export function hasCodexActivity(snapshot: CodexSnapshot): boolean {
    return snapshot.turns.length > 0 || snapshot.gaps.length > 0 || snapshot.rolledBack === true;
}

/** Pure whole-file parser; no current clock, database, Hook identity, or prompt-text heuristics. */
export function parseCodexRollout(content: string, sourcePath = ''): CodexSnapshot {
    const state = initialState(sourcePath);
    consumeLines(state, content);
    return snapshotOf(state);
}

async function bytes(handle: Awaited<ReturnType<typeof open>>, start: number, size: number, progress?: () => void): Promise<Buffer> {
    const buffer = Buffer.alloc(size);
    const result = await handle.read(buffer, 0, size, start);
    if (result.bytesRead) progress?.();
    return buffer.subarray(0, result.bytesRead);
}
// A hook may supply a pipe or the file may be replaced between discovery and open.
export function openRollout(path: string) {
    return open(path, constants.O_RDONLY | constants.O_NONBLOCK);
}
// Version 15 changed child attribution. Plain v14 sessions have the same parser state.
export function restoreCodexReader(state: CodexReaderState | undefined): CodexReaderState | undefined {
    if (!state || state.version === codexReaderVersion) return state;
    // v15 and v16 have the same parser state once checkpoint references are restored.
    if ([15, 16].includes(Number(state.version))) return { ...state, version: codexReaderVersion };
    if (Number(state.version) === 14 && !state.parser.snapshot.turns.some(turn =>
        turn.expectedChildren.length || turn.records.some(record => privateCollaboration(toolName(record.message)))))
        return { ...state, version: codexReaderVersion };
}

/** Persist the checkpoint after committing its events. Retry partial lines on the next append. */
export async function readCodexRollout(path: string, previous?: CodexReaderState, unchangedSnapshot?: CodexSnapshot, progress?: () => void): Promise<{ snapshot: CodexSnapshot; state: CodexReaderState; changed: boolean }> {
    const handle = await openRollout(path);
    try {
        const stat = await handle.stat();
        if (!stat.isFile()) throw new Error('Expected a regular Codex rollout file');
        const fileIdentity = `${stat.dev}:${stat.ino}`;
        let reusable = previous?.version === codexReaderVersion && previous.fileIdentity === fileIdentity && previous.byteOffset <= stat.size && !(stat.size === previous.observedSize && stat.mtimeMs !== previous.modifiedAt);
        if (reusable && previous && (stat.size !== previous.observedSize || stat.ctimeMs !== previous.changedAt)) {
            const prefix = await bytes(handle, 0, previous.prefixLength, progress);
            const tail = await bytes(handle, previous.byteOffset - previous.tailLength, previous.tailLength, progress);
            reusable = digest(prefix) === previous.prefixDigest && digest(tail) === previous.tailDigest;
        }
        if (reusable && previous && stat.size === previous.observedSize) {
            const state = previous.changedAt === stat.ctimeMs ? previous : { ...previous, changedAt: stat.ctimeMs };
            return { snapshot: unchangedSnapshot ?? snapshotOf(previous.parser, previous.byteOffset < stat.size), state, changed: false };
        }
        const parser = reusable && previous ? copyForAppend(previous.parser) : initialState(path);
        let byteOffset = reusable && previous ? previous.byteOffset : 0;
        const appended = await bytes(handle, byteOffset, stat.size - byteOffset, progress);
        const newline = appended.lastIndexOf(10);
        if (newline >= 0) {
            consumeLines(parser, appended.subarray(0, newline + 1).toString('utf8'));
            byteOffset += newline + 1;
        }
        const prefixLength = Math.min(byteOffset, 4096), tailLength = Math.min(byteOffset, 4096);
        const state: CodexReaderState = { version: codexReaderVersion, fileIdentity, observedSize: stat.size, modifiedAt: stat.mtimeMs, changedAt: stat.ctimeMs, byteOffset, prefixLength, tailLength,
            prefixDigest: digest(await bytes(handle, 0, prefixLength, progress)), tailDigest: digest(await bytes(handle, byteOffset - tailLength, tailLength, progress)), parser };
        return { snapshot: snapshotOf(parser, byteOffset < stat.size), state, changed: !reusable || byteOffset !== previous?.byteOffset || stat.size !== previous?.observedSize };
    } finally { await handle.close(); }
}
