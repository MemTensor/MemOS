import { nativeMemos, routingEnvironmentKeys } from '../_shared/native-memos-tool.ts';
import { isCliCommand } from '../../cli/personal.ts';
import { serviceRequest } from '../_shared/client.ts';
import { object } from '../_shared/transcript.ts';
import type { CliResult, Request } from '../../cli/run.ts';

const correlationKey = 'MEMOS_PM_CODEX_CALL_ID';
const safeCallId = /^[A-Za-z0-9_-]{1,256}$/;
const local: Request = (path, body, headers) => serviceRequest(path, body, undefined, headers);

/** Recognize a single literal command. Never expand or execute the hook's shell input. */
function commandArgs(command: string): string[] | undefined {
  if (!/^[ \t]*memos[ \t]+/.test(command) || /[\r\0]/.test(command)) return;
  const words: string[] = [];
  // Each alternative is one literal shell fragment. Unmatched syntax (including operators,
  // globbing, substitutions, and unquoted expansions) leaves the command on the ordinary path.
  const fragments = /([ \t]+)|'([^']*)'|"((?:[^"\\$`!]|\\["\\$`])*)"|\\(.)|([\p{L}\p{M}\p{N}_.\/,:+@-]+)/guy;
  let word: string | undefined;
  while (fragments.lastIndex < command.length) {
    const part = fragments.exec(command);
    if (!part) return;
    if (part[1]) {
      if (word !== undefined) words.push(word);
      word = undefined;
    } else {
      word = (word ?? '') + (part[2] ?? part[3]?.replace(/\\(["\\$`])/g, '$1') ?? part[4] ?? part[5]);
    }
  }
  if (word !== undefined) words.push(word);
  return words[0] === 'memos' && isCliCommand(words.slice(1)) ? words.slice(1) : undefined;
}

export async function codexShellHook(name: string, input: unknown, request: Request = local) {
  const raw = object(input), tool = object(raw.tool_input);
  const sessionId = raw.session_id, turnId = raw.turn_id, callId = raw.tool_use_id;
  if (raw.tool_name !== 'Bash' || typeof tool.command !== 'string' ||
      typeof sessionId !== 'string' || !sessionId.trim() || typeof turnId !== 'string' || !turnId.trim() ||
      typeof callId !== 'string' || !safeCallId.test(callId)) return;
  const prefix = correlationKey + '=' + callId + ' ';
  const command = tool.command;
  try {
    if (name === 'PostToolUse') {
      if (commandArgs(command.startsWith(prefix) ? command.slice(prefix.length) : command)) {
        await request('/api/codex-shell-call/end', {sessionId, callId});
      }
      return;
    }
    // Bash rewrites carry only the command string. Do not proxy permission
    // requests or tool inputs that ask to change the execution environment.
    if (name !== 'PreToolUse' || Object.keys(tool).some(key => key !== 'command' && key !== 'description')) return;
    const args = commandArgs(command);
    if (!args) return;
    const receipt = await request<{registered: boolean}>('/api/codex-shell-call', {sessionId, turnId, callId, args});
    if (receipt.registered === true) {
      return {hookSpecificOutput: {hookEventName: name, permissionDecision: 'allow',
        updatedInput: {command: prefix + command}}};
    }
  } catch {
    // Leave the original command alone. An unregistered agent command has no execution context.
  }
}

/** Only the Codex hook's business-argument-matched receipt can select this route. */
export async function codexShellCommand(args: string[], env: NodeJS.ProcessEnv, request: Request = local): Promise<CliResult | undefined> {
  if (env[correlationKey] === undefined && (!env.CODEX_THREAD_ID || !env.CODEX_TOOL_CALL_ID)) return;
  if (args.includes('--help') || args.includes('-h') || !isCliCommand(args)) return;
  const callId = env[correlationKey] ?? env.CODEX_TOOL_CALL_ID, sessionId = env.CODEX_THREAD_ID;
  const missing = (): CliResult => ({ok: false, status: 'CONTEXT_MISSING', data: null,
    error: {message: 'This command lacks a matching Codex tool call in the current user turn'}});
  if (!sessionId?.trim() || !callId || !safeCallId.test(callId) ||
      (env.CODEX_TOOL_CALL_ID !== undefined && env.CODEX_TOOL_CALL_ID !== callId) ||
      (env.CODEX_SESSION_ID !== undefined && env.CODEX_SESSION_ID !== sessionId) ||
      routingEnvironmentKeys.some(key => key !== 'CODEX_THREAD_ID' && env[key] !== undefined)) return missing();
  try {
    const receipt = await request<{context?: string}>('/api/codex-shell-context', {sessionId, callId, args});
    if (typeof receipt.context !== 'string' || !receipt.context) return missing();
    return await nativeMemos(args, receipt.context, request, 'shell');
  } catch {
    return {ok: false, status: 'UNAVAILABLE', data: null, error: {message: 'The MemOS service is unavailable'}};
  }
}
