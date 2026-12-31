import { commandArgs, missingShellContextMessage } from '../_shared/shell-command.ts';
import { hasCodexShellConflict } from '../_shared/shell.ts';
import { nativeMemos } from '../_shared/native-memos-tool.ts';
import { isCliCommand, isCliSearch } from '../../cli/personal.ts';
import { serviceRequest, searchIOFailure } from '../_shared/client.ts';
import { searchIdentityMs, withSearchIdentity } from '../_shared/deadline.ts';
import { object } from '../_shared/transcript.ts';
import type { CliResult, Request } from '../../cli/run.ts';
import type { HookAuthorization } from './authorization.ts';

const correlationKey = 'MEMOS_PM_CODEX_CALL_ID';
const searchTimeKey = 'MEMOS_PM_CODEX_SEARCH_MS';
const searchErrorKey = 'MEMOS_PM_CODEX_SEARCH_ERROR';
const safeCallId = /^[A-Za-z0-9_-]{1,256}$/;
const local: Request = (path, body, headers) => serviceRequest(path, body, undefined, headers);

function failedSearchOutput(response: unknown) {
  const output = object(response).stdout ?? object(response).output ?? response;
  let result = output;
  if (typeof output === 'string') {
    if (['IO_BUSY', 'IO_STALLED'].some(code => output.trim() === 'UNAVAILABLE — ' + searchIOFailure({code})?.error.message))
      return true;
    try { result = JSON.parse(output); } catch { return false; }
  }
  const value = object(result);
  return value.ok === false && value.status === 'UNAVAILABLE' && value.data === null && !!searchIOFailure(value.error);
}

export async function codexShellHook(name: string, input: unknown, request: Request = local) {
  const raw = object(input), tool = object(raw.tool_input);
  const sessionId = raw.session_id, turnId = raw.turn_id, callId = raw.tool_use_id;
  if (raw.tool_name !== 'Bash' || typeof tool.command !== 'string' ||
      typeof sessionId !== 'string' || !sessionId.trim() || typeof turnId !== 'string' || !turnId.trim() ||
      typeof callId !== 'string' || !safeCallId.test(callId)) return;
  const prefix = correlationKey + '=' + callId + ' ';
  const command = tool.command;
  if (name === 'PostToolUse') {
    const original = command.startsWith(prefix) ? command.slice(prefix.length) : command;
    const marker = command.startsWith(prefix) ? original.match(/^MEMOS_PM_CODEX_SEARCH_(?:MS=\d+|ERROR=(IO_BUSY|IO_STALLED)) /) : null;
    const args = commandArgs(original.slice(marker?.[0].length ?? 0));
    if (!args) return;
    const failed = isCliSearch(args) && (!!marker?.[1] || failedSearchOutput(raw.tool_response));
    try {
      // A failed call can only need best-effort cleanup on the existing local service.
      await withSearchIdentity(failed ? Date.now() + 250 : undefined,
        () => request('/api/codex-shell-call/end', {sessionId, callId}));
    } catch { /* Ending a ticket is best effort. */ }
    // The rollout is still captured in the background. Avoid blocking again on its synchronous wake-up.
    if (failed) return null;
    return;
  }
  // Bash rewrites carry only the command string. Do not proxy permission
  // requests or tool inputs that ask to change the execution environment.
  if (name !== 'PreToolUse' || Object.keys(tool).some(key => key !== 'command' && key !== 'description')) return;
  const args = commandArgs(command);
  if (!args) return;
  const search = isCliSearch(args);
  const deadlineAt = search ? Date.now() + searchIdentityMs : undefined;
  const rewrite = (marker = '') => ({hookSpecificOutput: {hookEventName: name, permissionDecision: 'allow',
    updatedInput: {command: prefix + marker + command}}});
  try {
    const receipt = await withSearchIdentity(deadlineAt,
      () => request<{registered: boolean}>('/api/codex-shell-call', {sessionId, turnId, callId, args}));
    if (receipt.registered === true) return rewrite(deadlineAt === undefined ? ''
      : searchTimeKey + '=' + Math.max(0, deadlineAt - Date.now()) + ' ');
  } catch (error) {
    const failure = search && searchIOFailure(error);
    if (failure) return rewrite(searchErrorKey + '=' + failure.error.code + ' ');
    // Otherwise leave the original command alone. Unregistered calls have no execution context.
  }
}

function shellContextFailure(code: string, message: string): CliResult {
  return {ok: false, status: 'CONTEXT_MISSING', data: null, error: {code, message}};
}

/** Diagnose failed receipts only; a healthy command never needs an inventory query. */
async function missingShellContext(request: Request): Promise<CliResult> {
  try {
    const authorization = await request<HookAuthorization>('/api/adapters/codex-cli/authorization', undefined);
    // Other callbacks (for example Stop) do not register shell tickets. Do not
    // attribute this failure to their authorization or guess from pending alone.
    const issue = authorization.status === 'pending' && authorization.issues?.find(issue => issue.eventName === 'PreToolUse');
    if (issue && issue.reason === 'untrusted') return shellContextFailure('CODEX_HOOK_APPROVAL_REQUIRED',
      'The MemOS Codex PreToolUse hook is not trusted or its definition has changed. Review and trust MemOS in ChatGPT Settings > Hooks / Review hooks (CLI: /hooks), then reload the session.');
    if (issue && issue.reason === 'disabled') return shellContextFailure('CODEX_HOOK_DISABLED',
      'The MemOS Codex PreToolUse hook is disabled. Enable it in ChatGPT Settings > Hooks (CLI: /hooks), then reload the session.');
    if (issue && issue.reason === 'missing') return shellContextFailure('CODEX_HOOK_MISSING',
      'The MemOS Codex PreToolUse hook is missing or differs from the installed definition. Update the MemOS integration for ChatGPT, review its hooks, then reload the session.');
  } catch { /* An unavailable inventory is not evidence of an authorization problem. */ }
  return shellContextFailure('CODEX_SHELL_CONTEXT_MISSING',
    missingShellContextMessage + ' If the issue persists, inspect the Codex PreToolUse hook.');
}

/** Only the Codex hook's business-argument-matched receipt can select this route. */
export async function codexShellCommand(args: string[], env: NodeJS.ProcessEnv, request: Request = local): Promise<CliResult | undefined> {
  if (env[correlationKey] === undefined && !env.CODEX_THREAD_ID) return;
  if (args.includes('--help') || args.includes('-h') || !isCliCommand(args)) return;
  const callId = env[correlationKey] ?? env.CODEX_TOOL_CALL_ID, sessionId = env.CODEX_THREAD_ID;
  if (!sessionId?.trim() || (callId !== undefined && (!callId || !safeCallId.test(callId))) ||
      (env.CODEX_TOOL_CALL_ID !== undefined && env.CODEX_TOOL_CALL_ID !== callId) ||
      (env.CODEX_SESSION_ID !== undefined && env.CODEX_SESSION_ID !== sessionId) ||
      hasCodexShellConflict(env)) return shellContextFailure(
        'CODEX_IDENTITY_MISMATCH', 'This tool execution has missing, invalid or conflicting Codex identity metadata. Do not set identity environment variables manually.');
  const search = isCliSearch(args);
  const registrationFailure = search && env[correlationKey] && searchIOFailure({code: env[searchErrorKey]});
  if (registrationFailure) return registrationFailure;
  if (callId === undefined) return await missingShellContext(request);
  const start = Date.now();
  const deadlineAt = search ? start + Math.min(searchIdentityMs, Number(env[searchTimeKey] ?? searchIdentityMs)) : undefined;
  try {
    // The short timer includes discovery. The service independently deducts its saved registration cost.
    const receipt = await withSearchIdentity(deadlineAt, () =>
      request<{context?: string; identityDeadlineAt?: number}>('/api/codex-shell-context', {sessionId, callId, args},
        search ? { 'x-memos-deadline-at': String(start + searchIdentityMs) } : undefined));
    if (typeof receipt.context !== 'string' || !receipt.context) return await missingShellContext(request);
    if (deadlineAt === undefined) return await nativeMemos(args, receipt.context, request, 'shell');
    // The service deducts registration time but excludes any wait for human approval.
    const until = Math.min(deadlineAt, receipt.identityDeadlineAt ?? deadlineAt);
    const searchRequest: Request = <T>(path: string, body: unknown, headers?: Record<string, string>) =>
      path === '/api/search' ? request<T>(path, body, {...headers, 'x-memos-deadline-at': String(until)})
        : withSearchIdentity(until, () => request<T>(path, body, headers));
    return await nativeMemos(args, receipt.context, searchRequest, 'shell');
  } catch (error) {
    const failure = search && searchIOFailure(error);
    return failure || {ok: false, status: 'UNAVAILABLE', data: null, error: {message: 'The MemOS service is unavailable'}};
  }
}
