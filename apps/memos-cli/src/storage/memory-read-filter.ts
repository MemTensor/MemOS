import type { Message } from '../adapters/types.ts';
import { object } from '../adapters/_shared/transcript.ts';
import { commandArgs } from '../adapters/_shared/shell-command.ts';
import { mcpText, only } from '../adapters/_shared/tool-result.ts';
import { commandName, outputOptions } from '../cli/personal.ts';
import { validateMcpCall } from '../mcp/tools.ts';

type Row = {
    message?: unknown; originSessionId?: unknown; nativeSessionId?: unknown; sessionId?: unknown;
    nativeTurnId?: unknown; conversationId?: unknown;
};
type Read = 'search' | 'list' | 'show' | 'messages' | 'overview';
type Operation = { read: Read; plain?: boolean; echo?: boolean };
const tools = new Map<string, Read>([
    ['search_project_memory', 'search'], ['list_topics', 'list'], ['list_memories', 'list'],
    ['get_memory', 'show'], ['get_source_messages', 'messages'],
]);
const namespace = /^(?:mcp__memos__|mcp__memos_project_memory__|mcp__plugin_memos-project-memory_memos__|memos__|memos_)/;
const shell = /^(?:bash|shell|exec_command|run_terminal_command|run_command|execute_command|terminal|mcp__workspace__bash)$/i;
const hostPrefix = /^(?:MEMOS_PM_TOOL_CALL='[^']*' |MEMOS_PM_CODEX_CALL_ID=[\w-]+ (?:MEMOS_PM_CODEX_SEARCH_(?:MS=\d+|ERROR=\w+) )?)/;

function parse(value: unknown): unknown {
    if (typeof value !== 'string') return value;
    try { return JSON.parse(value); } catch { return value; }
}

function cli(argv: unknown): Operation | undefined {
    if (!Array.isArray(argv) || !argv.every(arg => typeof arg === 'string') || argv.includes('--help') || argv.includes('-h')) return;
    try {
        const { args, format } = outputOptions(argv);
        const name = commandName(args);
        if (name === 'space bind' || name === 'space create') return { read: 'overview' };
        if (name === 'search' || name === 'list' || name === 'show' || name === 'messages') return { read: name, plain: format === 'text' };
    } catch { /* Invalid output flags are not a read. */ }
}

function operation(call: unknown): Operation | undefined {
    const fn = object(object(call).function), name = fn.name;
    // Only a literal, single-command echo. Do not interpret scripts or derived output.
    if (name === 'exec' && typeof fn.arguments === 'string') {
        const match = /^text\(await tools\.exec_command\(\{cmd:`([^`$\\]+)`(?:,\w+:(?:\d+|"[^"\\]*"))*\}\)\);?$/.exec(fn.arguments.trim());
        const op = match && cli(commandArgs(match[1]!));
        return op ? { ...op, echo: true } : undefined;
    }
    if (typeof name !== 'string') return;
    const native = name === 'memos' || name === 'mcp__memos_project_memory__memos';
    if (!native && !shell.test(name) && !namespace.test(name) && name !== 'CallMcpTool') return;
    const input = parse(fn.arguments), args = object(input);
    if (native) return cli(args.args);
    if (shell.test(name)) {
        let cmd = args.cmd ?? args.command ?? args.CommandLine;
        if (Array.isArray(cmd)) {
            if (cmd[0] === 'memos') return cli(cmd.slice(1));
            if (cmd.length !== 3 || !/(?:^|\/)(?:ba|z|fi)?sh$/.test(cmd[0]) || !/^-[a-z]*c$/.test(cmd[1])) return;
            cmd = cmd[2];
        }
        if (typeof cmd === 'string') return cli(commandArgs(cmd.trim().replace(hostPrefix, '')));
        return;
    }
    const forwarded = name === 'CallMcpTool' && args.server === 'memos';
    const tool = forwarded ? args.toolName : namespace.test(name) ? name.replace(namespace, '') : undefined;
    if (typeof tool === 'string' && tools.has(tool) && !validateMcpCall(tool, forwarded ? args.arguments : input))
        return { read: tools.get(tool)! };
}

const nonempty = (value: unknown) => Array.isArray(value) && value.length > 0;
const text = (value: unknown) => typeof value === 'string' && !!value.trim();

// Only inspect the response of an identified read. Never look for memory keywords in business text.
function hit({ read, plain, echo }: Operation, content: unknown): boolean {
    let value = parse(content);
    if (echo) {
        if (!Array.isArray(value) || value.length !== 2 || !value.every(block => object(block).type === 'input_text')
            || !/^Script completed\nWall time [\d.]+ seconds\nOutput:\n$/.test(String(object(value[0]).text))) return false;
        const result = object(parse(object(value[1]).text));
        if (result.exit_code !== 0 || typeof result.output !== 'string') return false;
        value = parse(result.output.replace(/^Warning: truncated output \(original token count: \d+\)\nTotal output lines: \d+\n\n/, ''));
    }
    const wrapper = object(value);
    if (wrapper.exit_code === 0 && only(wrapper, ['exit_code', 'content'])) value = parse(wrapper.content);
    else if (wrapper.exitCode === 0 && only(wrapper, ['exitCode', 'output'])) value = parse(wrapper.output);
    else if (object(wrapper.success).structuredContent && only(wrapper, ['success'])) value = object(wrapper.success).structuredContent;
    else if (wrapper.structuredContent || Array.isArray(value)) value = parse(mcpText(value));

    // A truncated reply is evidence only inside the host's saved-output format.
    if (typeof value === 'string') {
        const preview = /^<persisted-output>\nOutput too large .+\n\nPreview \(first .+\):\n([\s\S]+)\n\.\.\.\n<\/persisted-output>$/.exec(value)?.[1];
        if (!preview && !/saved output|grep this path/i.test(value.slice(-250))) return false;
        const body = preview ?? value;
        if (read === 'search')
            return !!preview && /^\{"ok":true,"status":"FOUND","data":\{"content":"[^"\s]/.test(body)
                || body.startsWith('{"ok":true,"status":"FOUND","data":{"project_detail_list":') && /"\w+":\[\{/.test(body);
        return read === 'list' && body.startsWith('{"ok":true,"status":"OK","data":') && /"(topic|entry)_detail_list":\[\{/.test(body);
    }
    const result = object(value);
    if (result.error || result.is_error || result.isError || result.exit_code || result.exitCode) return false;
    if (read === 'overview') return result.ok === true && ['BOUND', 'CREATED'].includes(String(result.status))
        && /^Project memory overview\n\s*\S/.test(String(object(result.data).overview));
    // --format text prints just data. Personal reads can contain an extra cloud envelope.
    if (!plain && (result.ok !== true || (read === 'search'
        ? result.status !== 'FOUND' : !['OK', 'SUCCESS'].includes(String(result.status))))) return false;
    if (plain && ('status' in result || 'ok' in result)) return false;
    const payload = plain ? result : object(result.data);
    const data = object(payload.data ?? payload);
    switch (read) {
        case 'search': return text(data.content) || Object.values(object(data.project_detail_list)).some(nonempty);
        case 'list': return (Array.isArray(data.spaces) ? data.spaces : [data]).some(page =>
            ['topic_detail_list', 'entry_detail_list', 'memory_detail_list', 'preference_detail_list', 'tool_memory_detail_list']
                .some(field => nonempty(object(page)[field])));
        case 'show': return [data.content, data.topic_summary, data.topic_description, data.memory].some(text);
        case 'messages': return nonempty(data.messages ?? data.message_detail_list ?? data.message_list);
    }
}

/** Work on whole normalized messages before budgeting. Ambiguous IDs never establish ownership. */
export function filterMemoryReadMessages<T extends Row>(rows: T[], sessionId?: string): T[] {
    const calls = new Map<string, Operation | undefined>(), results = new Map<string, T | undefined>();
    const key = (row: T, id: unknown) => {
        const session = row.originSessionId ?? row.nativeSessionId ?? row.sessionId ?? sessionId;
        const turn = row.nativeTurnId ?? row.conversationId;
        return session && turn && typeof id === 'string' && id ? JSON.stringify([session, turn, id]) : '';
    };
    for (const row of rows) {
        const message = row.message as Message;
        if (message.role === 'assistant' && Array.isArray(message.tool_calls)) {
            for (const call of message.tool_calls) {
                const id = key(row, object(call).id);
                if (id) calls.set(id, calls.has(id) ? undefined : operation(call));
            }
        } else if (message.role === 'tool') {
            const id = key(row, message.tool_call_id);
            if (id) results.set(id, results.has(id) ? undefined : row);
        }
    }
    const omit = new Set<T>(), successful = new Set<string>();
    for (const [id, op] of calls) {
        const row = results.get(id);
        if (!op || !row || !hit(op, (row.message as Message).content)) continue;
        omit.add(row);
        if (op.read !== 'overview') successful.add(id);
    }
    if (!omit.size) return rows;
    return rows.filter(row => {
        if (omit.has(row)) return false;
        const m = row.message as Message;
        if (m.role !== 'assistant' || m.content || !Array.isArray(m.tool_calls) || !m.tool_calls.length) return true;
        return !m.tool_calls.every(call => successful.has(key(row, object(call).id)));
    });
}
