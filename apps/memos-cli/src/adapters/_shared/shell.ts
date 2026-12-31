import { shellAdapters } from '../shell-registry.ts';
import { commandArgs, missingShellContextMessage } from './shell-command.ts';
import { nativeMemos, routingEnvironmentKeys } from './native-memos-tool.ts';
import { object } from './transcript.ts';
import { serviceRequest } from './client.ts';
import type { CliResult, Request } from '../../cli/run.ts';

const local: Request = (path, body, headers) => serviceRequest(path, body, undefined, headers);
const allowedFields = new Set(['command', 'description', 'cwd', 'working_directory', 'timeout', 'timeout_ms', 'block_until_ms']);

/** Hook-owned correlation is not a model argument and never carries the private token. */
export async function hostShellHook(agentType: string, name: string, input: unknown, request: Request = local) {
    const adapter = shellAdapters.get(agentType);
    if (!adapter) return;
    const raw = object(input), shell = adapter.input(raw);
    if (!shell?.sessionId || !shell.callId) return;
    const { sessionId, turnId, callId, tool } = shell;
    const event = name.toLowerCase().replace(/[_-]/g, '');
    const command = tool[adapter.commandKey ?? 'command'];
    if (event === 'posttoolusefailure' || event === 'posttooluse') {
        // Failure callbacks may omit or change tool input. Only the exact host call can be ended.
        const memos = typeof command === 'string' && /^[ \t]*(memos[ \t]|MEMOS_PM_TOOL_CALL=)/.test(command);
        if (!memos && !(event === 'posttoolusefailure' && command === undefined)) return;
        await request('/api/shell-call/end', { agentType, sessionId, callId }).catch(() => {});
        return;
    }
    if (event !== 'pretooluse' || typeof command !== 'string') return;
    const args = adapter.parseCommand ? await adapter.parseCommand(command) : commandArgs(command);
    if (!args || !(adapter.accepts?.(tool) ?? Object.keys(tool).every(key => allowedFields.has(key)))) return;
    let registered = false;
    if (turnId && sessionId !== turnId && !raw.agent_id && !raw.agentId && (!raw.rootConversationId || raw.rootConversationId === sessionId)) {
        const receipt = await request<{ registered: boolean }>('/api/shell-call',
            { agentType, sessionId, turnId, callId, args }).catch(() => undefined);
        registered = receipt?.registered === true;
    }
    // Invalid or duplicate hooks must not borrow a pending call, even with the same ID.
    const carrier = registered ? JSON.stringify(adapter.boundSession ? { agentType, callId } : { agentType, sessionId, callId }) : '';
    const prefix = "MEMOS_PM_TOOL_CALL='" + carrier.replace(/'/g, "'\\''") + "' ";
    return adapter.update(tool, prefix + command);
}

// A parent session is not a call. Only an explicit child hook can disambiguate nesting.
export function hasCodexShellConflict(env: NodeJS.ProcessEnv) {
    const marked = env.MEMOS_PM_CODEX_CALL_ID !== undefined;
    if (!marked && env.CLAUDE_CODE_SESSION_ID !== undefined) return true;
    return routingEnvironmentKeys.some(key => {
        if (key === 'CODEX_THREAD_ID' || env[key] === undefined) return false;
        if (key === 'MEMOS_PM_BIND_SESSION' && marked)
            return !shellAdapters.get('claude-code')?.boundSession?.(env)?.trim();
        return true;
    });
}

export async function hostShellCommand(args: string[], env: NodeJS.ProcessEnv, request: Request = local): Promise<CliResult | undefined> {
    const fail = (): CliResult => ({ ok: false, status: 'CONTEXT_MISSING', data: null,
        error: { message: missingShellContextMessage } });
    async function redeem(agentType: string, sessionId: string, callId: string): Promise<CliResult> {
        try {
            const result = await request<{ context?: string }>('/api/shell-context', { agentType, sessionId, callId, args });
            return result.context ? await nativeMemos(args, result.context, request, 'shell') : fail();
        } catch {
            return { ok: false, status: 'UNAVAILABLE', data: null, error: { message: 'MemOS execution context is unavailable' } };
        }
    }
    if (env.DSH_MEMOS_CALL_ID !== undefined) {
        if (!env.DSH_MEMOS_CALL_ID.trim() || env.DSH_SHELL !== '1' || !env.DSH_SESSION_ID?.trim() ||
            routingEnvironmentKeys.some(key => key !== 'DSH_SESSION_ID' && env[key] !== undefined)) return fail();
        return redeem('deepseek-harness', env.DSH_SESSION_ID, env.DSH_MEMOS_CALL_ID);
    }
    if (env.MEMOS_PM_TOOL_CALL === undefined) return;
    let identity: Record<string, unknown>;
    try { identity = object(JSON.parse(env.MEMOS_PM_TOOL_CALL)); } catch { return fail(); }
    const { agentType, callId } = identity;
    if (typeof agentType !== 'string' || typeof callId !== 'string' || !callId.trim()) return fail();
    const adapter = shellAdapters.get(agentType);
    if (!adapter || Object.keys(identity).sort().join(',') !== (adapter.boundSession ? 'agentType,callId' : 'agentType,callId,sessionId')) return fail();
    if (agentType === 'claude-code' && env.MEMOS_PM_CODEX_CALL_ID !== undefined)
        return { ok: false, status: 'CONTEXT_MISSING', data: null,
            error: { code: 'CONTEXT_MISMATCH', message: 'Conflicting Claude Code and Codex tool calls.' } };
    const sessionId = adapter.boundSession ? adapter.boundSession(env) : identity.sessionId;
    if (typeof sessionId !== 'string' || !sessionId.trim() || routingEnvironmentKeys.some(key =>
        key !== 'MEMOS_PM_TOOL_CALL' && !(adapter.boundSession && key === 'MEMOS_PM_BIND_SESSION') &&
        !(agentType === 'claude-code' && key === 'CODEX_THREAD_ID') && env[key] !== undefined)) return fail();
    return redeem(agentType, sessionId, callId);
}
