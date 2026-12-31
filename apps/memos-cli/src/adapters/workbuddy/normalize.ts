import { encoded, only } from '../_shared/tool-result.ts';
import { plainToolText } from '../_shared/message-content.ts';
import type { Message, TraceInput } from '../types.ts';
import { asMessage, isoTime, object, textField } from '../_shared/transcript.ts';

export function workBuddySource(raw: Record<string,unknown>) {
    const session = textField(raw,'sessionId');
    const kind = raw.type === 'function_call' ? 'call' : raw.type === 'function_call_result' ? 'result' : raw.type;
    const id = textField(raw,kind==='call'||kind==='result'?'callId':'id');
    if (session && id && (kind==='message'||kind==='call'||kind==='result'||kind==='reasoning'))
        return `workbuddy:${session}:${kind}:${id}`;
}

/** WorkBuddy stores execution events outside ordinary role-bearing messages. */
export function normalizeWorkBuddyRecord(record: TraceInput): TraceInput {
    const raw = object(record.raw);
    const nativeMessage = asMessage(raw);
    const unwrap = raw.type === 'message' && raw.role === 'user'
        && (!record.message || JSON.stringify(record.message.content) === JSON.stringify(nativeMessage?.content));
    let message: Message | undefined = record.message ?? nativeMessage;
    if (!message && raw.type === 'function_call') {
        const id = textField(raw, 'callId'), name = textField(raw, 'name');
        if (id && name) message = { role: 'assistant', content: '', tool_calls: [{ id, type: 'function', function: {
            name, arguments: typeof raw.arguments === 'string' ? raw.arguments : JSON.stringify(raw.arguments ?? {}),
        } }] };
    } else if (!message && raw.type === 'function_call_result') {
        const id = textField(raw, 'callId');
        // WorkBuddy 5.13.1 records a failed tool as incomplete even after returning an error.
        const error = textField(object(object(raw.providerData).toolResult), 'error');
        const output = typeof raw.output === 'string' ? raw.output : textField(object(raw.output), 'text');
        const isError = raw.status === 'incomplete' ? !!(error?.trim() && output?.trim())
            : typeof raw.isError === 'boolean' ? raw.isError : raw.status === 'failed' ? true : undefined;
        if (id) message = { role: 'tool', tool_call_id: id,
            content: typeof raw.output === 'string' ? raw.output : raw.output === undefined ? '' : JSON.stringify(raw.output),
            ...(typeof raw.name === 'string' ? { name: raw.name } : {}),
            ...(isError === undefined ? {} : { isError }),
        };
    }
    const nativeTurnId = textField(object(raw.providerData), 'conversationRequestId') ?? record.nativeTurnId;
    const sourceId = workBuddySource(raw) ?? record.sourceId;
    if (message) {
        const original = message;
        let content = message.content;
        if (message.role !== 'tool') {
            let unwrapped = false;
            if (unwrap && Array.isArray(content)) {
                const split = splitUserContent(content);
                if (split) { content = split; unwrapped = true; }
            }
            const clean = (text: string) => {
                if (!unwrap || unwrapped) return text;
                const body = workBuddyUserText(text);
                if (body !== text) unwrapped = true;
                return body;
            };
            if (typeof content === 'string') content = clean(content);
            else if (Array.isArray(content)) content = content.map(value => {
                const block = object(value);
                if (!['text', 'input_text', 'output_text'].includes(String(block.type)) || typeof block.text !== 'string') return value;
                const { providerData: _provider, _meta: _meta, __codebuddyLocal: _local, ...body } = block;
                return { ...body, text: clean(block.text) };
            });
        }
        message = { role: message.role, content };
        for (const key of ['id', 'chat_time', 'role_id', 'role_name', 'tool_calls', 'tool_call_id', 'name', 'tool_input', 'isError', 'source', 'customType', 'isMeta', 'isSynthetic', 'synthetic', 'phase', 'channel']) {
            if (original[key] !== undefined) message[key] = original[key];
        }
    }
    return { ...record, sourceId, message, nativeTurnId };
}

/** WorkBuddy may put each reminder and the query in separate input_text blocks. */
function splitUserContent(blocks: unknown[]): unknown[] | undefined {
    let index = 0;
    for (const value of blocks) {
        const block = object(value);
        if (block.type !== 'input_text' || typeof block.text !== 'string') return;
        const text = block.text.trim();
        if (/^<system-reminder data-role="(?:user-context|current-context|additional-data)">/.test(text)
            && text.indexOf('</system-reminder>') === text.length - '</system-reminder>'.length) {
            index++;
            continue;
        }
        if (index && text.startsWith('<user_query>') && text.endsWith('</user_query>')) {
            const body = text.slice('<user_query>'.length, -'</user_query>'.length);
            return [{ ...block, text: body }, ...blocks.slice(index + 1)];
        }
        return;
    }
}

/** Only the complete native prefix is a host envelope; the user query is opaque. */
export function workBuddyUserText(text: string): string {
    let rest = text.trimStart();
    if (!/^<system-reminder data-role="(?:user-context|additional-data)">/.test(rest)) return text;
    while (rest.startsWith('<system-reminder')) {
        const match = /^<system-reminder data-role="(?:user-context|additional-data)">[\s\S]*?<\/system-reminder>\s*/.exec(rest);
        if (!match) throw new Error('WorkBuddy 用户消息封装不完整，不能安全提取任务正文');
        rest = rest.slice(match[0].length);
    }
    if (!rest.startsWith('<user_query>') || !rest.trimEnd().endsWith('</user_query>'))
        throw new Error('WorkBuddy 用户消息封装缺少完整 user_query，不能安全提取任务正文');
    return rest.trimEnd().slice('<user_query>'.length, -'</user_query>'.length);
}

/** Native WorkBuddy records carry the message timestamp outside provider bookkeeping. */
export function historyTime(raw: Record<string, unknown>): string | undefined {
    return isoTime(object(raw.message).chat_time) ?? isoTime(object(raw.message).timestamp) ?? isoTime(raw.chat_time) ?? isoTime(raw.timestamp);
}

export function internalWorkBuddyRecord(raw: Record<string,unknown>) {
    const data = object(raw.providerData);
    return raw.type === 'message' && raw.role === 'user' && data.isCompactInternal === true
        && data.startsNewUserRequest !== true && !data.isPtlRecovery && !data.isMediaBodyRecovery;
}

export function workBuddyMetadata(raw: Record<string,unknown>, retained: Record<string,unknown>) {
    for (const field of ['parentId','status','workBuddyEnd']) {
        if (typeof raw[field] === 'string') retained[field] = raw[field];
    }
    if (raw.type === 'function_call_result' && (typeof raw.output === 'string' || raw.output && typeof raw.output === 'object'))
        retained.toolOutputKind = typeof raw.output;
}

export function workBuddyToolResult(name:string,value:unknown) {
    const result=object(value);
    if (only(result, ['type', 'text']) && result.type === 'text' && typeof result.text === 'string') {
        return name.startsWith('mcp__memos_project_memory__')
            ? plainToolText(encoded(result.text)) ?? result.text : result.text;
    }
}

export function workBuddyResultRecord(raw:Record<string,unknown>) {
    return raw.type==='function_call_result';
}
