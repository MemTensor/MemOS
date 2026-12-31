import type { Message } from './types.ts';
import { object } from './_shared/transcript.ts';
import { encoded, mcpName, mcpText, only, shellOutput } from './_shared/tool-result.ts';
import { codexToolResult } from './codex-cli/messages.ts';
import { copilotToolResult } from './copilot-cli/capture.ts';
import { grokToolResult } from './grok-build/tool-result.ts';
import { kimiToolResult } from './kimi-code/wire.ts';
import { qwenWorkToolResult } from './qwenwork-cn/engine.ts';
import { workBuddyResultRecord, workBuddyToolResult } from './workbuddy/normalize.ts';

/** Only unwrap known host records, before budgeting. Never apply this to a frozen request or fragment. */
export function toolResultText(agent: string, raw: Record<string,unknown>, name: string, message: Message): string | undefined {
    const body = message.content;
    if (message.role !== 'tool' || raw.toolOutputKind === 'string' || typeof body !== 'string' || !/^[{"\[]/.test(body)) return;
    const hook = String(raw.hook_event_name ?? '').toLowerCase() === 'posttooluse';
    if (!hook && !(agent === 'workbuddy' && workBuddyResultRecord(raw))) {
        switch (agent) {
            case 'codex-cli': return codexToolResult(raw,body);
            case 'copilot-cli': return copilotToolResult(raw,body);
            case 'kimi-code': return kimiToolResult(raw,body);
            case 'qwenwork-cn': return qwenWorkToolResult(raw,body);
            default: return;
        }
    }
    const value = encoded(body);
    if (agent === 'grok-build') {
        const text = grokToolResult(raw,name,value);
        if (text !== undefined) return text;
    }
    if (raw.toolOutputKind !== 'object') return;
    if (agent === 'workbuddy') {
        const text = workBuddyToolResult(name,value);
        if (text !== undefined) return text;
    }
    const result = object(value);
    if (hook && /^(?:Shell|Bash|exec_command|run_command|terminal)$/i.test(name)
        && only(result, ['exitCode', 'output']) && result.exitCode === 0 && typeof result.output === 'string') {
        return shellOutput({ exitCode: 0 }, result.output);
    }
    if (mcpName(name)) return mcpText(value);
}
