import { claudeBatchEvent } from './profile.ts';
import { hostShellHook } from '../_shared/shell.ts';
import { object } from '../_shared/transcript.ts';
import type { Request } from '../../cli/run.ts';

export async function claudeShellHook(name: string, input: unknown, request?: Request) {
    // Successful CLI redemption already retired the credential. Batch cleanup covers leftovers.
    if (name === 'PostToolUse' && object(object(input).tool_response).interrupted === false) return;
    if (name !== claudeBatchEvent) return hostShellHook('claude-code', name, input, request);
    // Cancelled or denied tools may have no per-tool completion event.
    const { session_id, tool_calls } = object(input);
    if (!Array.isArray(tool_calls)) return;
    await Promise.all(tool_calls.map(item => {
        const { tool_name, tool_use_id, tool_input } = object(item);
        return hostShellHook('claude-code', 'PostToolUse', { session_id, tool_name, tool_use_id, tool_input }, request);
    }));
}
