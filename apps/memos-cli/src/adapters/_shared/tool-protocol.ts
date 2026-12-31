import type { Message } from '../types.ts';
import { object } from './transcript.ts';

/** Known events (L0) bypass recovery. L2 requires independent evidence of a mirror. */
export type ProtocolLevel = 'L0' | 'L1' | 'L2' | 'L3';

/** Only call after the host has identified a tool envelope. An ID alone can
 * locate a native pair, but cannot supply either side of that pair. */
export function toolEvidence(item: Record<string, unknown>) {
    const ids = [item.id, item.call_id, item.toolCallId, item.tool_call_id].filter(value => value !== undefined);
    const id = ids[0];
    if (typeof id !== 'string' || !id.trim() || id !== id.trim() || ids.some(value => value !== id)) return;
    const inputs = [item.arguments, item.input, item.args].filter(value => value !== undefined);
    const outputs = [item.output, item.outputs, item.result, item.results].filter(value => value !== undefined);
    if (item.error != null) return;
    if (!inputs.length && !outputs.length) return { id };
    if (inputs.length !== 1 || inputs[0] == null || outputs.length !== 1 || outputs[0] == null) return;
    const names = [item.name, item.tool, item.toolName, item.kind].filter(value => value !== undefined);
    const name = names[0];
    if (typeof name !== 'string' || !/^[\w-]+(?:\.[\w-]+)*$/.test(name) || names.some(value => value !== name)) return;
    const { status, success, isError } = item;
    if (status !== undefined && (typeof status !== 'string' || !['completed', 'succeeded', 'failed', 'error', 'cancelled'].includes(status))) return;
    if (success !== undefined && typeof success !== 'boolean' || isError !== undefined && typeof isError !== 'boolean') return;
    const outcomes = [success, isError === undefined ? undefined : !isError,
        status === undefined ? undefined : status === 'completed' || status === 'succeeded'].filter(value => value !== undefined);
    if (new Set(outcomes).size > 1) return;
    return { id, tool: { name, input: inputs[0], output: outputs[0] } };
}

/** A newly mapped result needs one earlier call and one result in the same turn.
 * Only inspect top-level blocks, never the contents of tool output. */
export function compatibleResultGap(messages: Message[]) {
    const expected = new Set<unknown>();
    for (const message of messages) {
        if (message.role !== 'assistant' || !Array.isArray(message.content)) continue;
        for (const part of message.content) {
            const block = object(part);
            if (block.type === 'tool_result' && block.expectedTool) expected.add(block.tool_use_id);
        }
    }
    if (!expected.size) return null;
    const calls = new Map<unknown, { name: unknown; time: string }>(), resolved = new Set<unknown>();
    for (const message of messages) {
        if (Array.isArray(message.tool_calls) && message.tool_calls.some(call => expected.has(object(call).id)) || expected.has(message.tool_call_id)) return 'unresolved_tool_result';
        if (!Array.isArray(message.content)) continue;
        for (const part of message.content) {
            const block = object(part);
            if (block.type === 'tool_use' && expected.has(block.id)) {
                if (message.role !== 'assistant' || calls.has(block.id) || block.input == null || !message.chat_time) return 'unresolved_tool_result';
                calls.set(block.id, { name: block.name, time: message.chat_time });
            }
            if (block.type !== 'tool_result' || !expected.has(block.tool_use_id)) continue;
            const id = block.tool_use_id, call = calls.get(id);
            if (typeof id !== 'string' || !id.trim() || !call || resolved.has(id) || call.name !== block.expectedTool
                || block.content == null || !message.chat_time || call.time > message.chat_time) return 'unresolved_tool_result';
            resolved.add(id);
        }
    }
    return null;
}
