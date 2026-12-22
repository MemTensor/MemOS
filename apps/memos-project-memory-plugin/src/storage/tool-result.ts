import { isDeepStrictEqual } from 'node:util';
import { plainToolText } from '../adapters/_shared/message-content.ts';
import { object } from '../adapters/_shared/transcript.ts';
import type { Message } from '../adapters/types.ts';

type Fields = Record<string, unknown>;
const only = (row: Fields, keys: string[]) => Object.keys(row).every(key => keys.includes(key));

// Adapter-generated JSON is compact. Refuse lossy parses, including duplicate keys
// and rounded integers. Never walk into an arbitrary tool's business JSON.
function encoded(text: string, formatted = false): unknown {
    try {
        const value: unknown = JSON.parse(text);
        const canonical = JSON.stringify(value);
        if (canonical === text) return value;
        // Ignore only whitespace outside JSON strings. Comparing the lexical
        // tokens still rejects duplicate keys and rounded numeric literals.
        if (formatted && canonical === text.replace(/"(?:[^"\\]|\\.)*"|[ \t\r\n]+/g,
            token => token.startsWith('"') ? token : '')) return value;
    } catch { /* Plain or truncated text is already the best available evidence. */ }
}

function mcpText(value: unknown, copilot: boolean, grok: boolean): string | undefined {
    if (Array.isArray(value)) return plainToolText(value);
    const result = object(value);
    if (!only(result, ['content', 'isError', 'structuredContent']) ||
        (result.isError !== undefined && result.isError !== false)) return;
    let text = copilot && typeof result.content === 'string' ? result.content : plainToolText(result.content);
    if (grok && Array.isArray(result.content) && result.content.length === 1) {
        const part = object(result.content[0]), nested = object(part.text);
        if (only(part, ['text']) && only(nested, ['text']) && typeof nested.text === 'string') text = nested.text;
    }
    if (text === undefined) return;
    if (result.structuredContent !== undefined) {
        try {
            if (!isDeepStrictEqual(encoded(text, true), result.structuredContent)) return;
        } catch { return; } // Excessively deep data cannot establish equivalence.
    }
    return text;
}

// Insert a complete JSON stdout verbatim, preserving its whitespace and numeric
// literals. Keep command metadata and exit status separate from the output.
function shellOutput(metadata: Fields, stdout: string): string | undefined {
    if (/^\s*[{\[]/.test(stdout)) {
        try {
            JSON.parse(stdout);
            return JSON.stringify(metadata).slice(0, -1) + ',"output":' + stdout + '}';
        } catch { /* Mixed output, including diagnostic lines, stays text. */ }
    }
}

function grokShell(result: Fields): string | undefined {
    const { output, output_for_prompt: prompt, ...metadata } = result;
    if (result.type !== 'Bash' || result.truncated || result.timed_out || result.signal || result.output_file ||
        result.exit_code !== 0 || !Array.isArray(output) || typeof prompt !== 'string') return;
    const frame = object(encoded(prompt));
    if (!only(frame, ['output', 'exitCode']) || frame.exitCode !== result.exit_code || typeof frame.output !== 'string') return;
    const bytes = Buffer.from(frame.output);
    if (bytes.length !== output.length || !output.every((byte, i) => byte === bytes[i])) return;
    return shellOutput(metadata, frame.output) ?? JSON.stringify({ ...metadata, output: frame.output });
}

/** Only unwrap known host records, before budgeting. Never apply this to a frozen request or fragment. */
export function toolResultText(agent: string, raw: Fields, name: string, message: Message): string | undefined {
    const body = message.content;
    if (message.role !== 'tool' || raw.toolOutputKind === 'string' || typeof body !== 'string' || !/^[{"\[]/.test(body)) return;
    const payload = object(raw.payload);
    const type = object(payload.item).type;
    const hook = String(raw.hook_event_name ?? '').toLowerCase() === 'posttooluse';
    const copilot = agent === 'copilot-cli' && raw.type === 'tool.execution_complete';
    const quoted = copilot || agent === 'kimi-code' && raw.type === 'tool.result'
        || agent === 'qwenwork-cn' && raw.type === 'tool_result';
    const workbuddy = agent === 'workbuddy' && (raw.type === 'function_call_result' || hook);
    const mcp = type === 'McpToolCall' || payload.type === 'mcp_call' ||
        (hook || workbuddy) && /^(?:mcp__|mcp[.:/]|memos__)/i.test(name);
    if (!hook && !quoted && !workbuddy && !mcp) return;
    if (type === 'CommandExecution') return;
    const value = encoded(body);
    if (quoted && typeof value === 'string') return value;
    const result = object(value);
    // Older hook traces discarded the distinction between literal JSON and
    // serialized output. Grok can independently confirm redundant data.
    if (hook && agent === 'grok-build' && name === 'run_terminal_command') return grokShell(result);
    if (mcp && agent === 'grok-build' && only(result, ['success'])) {
        const success = object(result.success);
        if (raw.toolOutputKind === 'object' || success.structuredContent !== undefined)
            return mcpText(success, false, true);
    }
    if ((hook || workbuddy) && raw.toolOutputKind !== 'object') return;
    if (workbuddy && only(result, ['type', 'text']) && result.type === 'text' && typeof result.text === 'string') {
        return name.startsWith('mcp__memos_project_memory__')
            ? plainToolText(encoded(result.text)) ?? result.text : result.text;
    }
    if (hook && /^(?:Shell|Bash|exec_command|run_command|terminal)$/i.test(name)
        && only(result, ['exitCode', 'output']) && result.exitCode === 0 && typeof result.output === 'string') {
        return shellOutput({ exitCode: 0 }, result.output);
    }
    if (mcp || copilot) return mcpText(value, copilot, false);
}
