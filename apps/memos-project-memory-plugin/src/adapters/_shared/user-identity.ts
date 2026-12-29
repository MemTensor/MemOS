import { createReadStream } from 'node:fs';
import { createInterface } from 'node:readline';
import { object, textField, transcriptRows } from './transcript.ts';
import { isInjected, isInternalTranscriptRecord } from './task-trace.ts';

export interface UserIdentity { nativeTurnId: string }

function nativeUser(value: unknown, agentType: string): Record<string, unknown> | undefined {
  const raw = object(value), message = object(raw.message), payload = object(raw.payload);
  const user = [message, raw, payload].find(row => row.role === 'user');
  if (!user || isInternalTranscriptRecord(agentType, raw) || [raw, message, payload, user].some(isInjected)) return;
  // A user-role envelope of tool results is execution output, not a new submission.
  if (Array.isArray(user.content) && user.content.length
    && user.content.every(part => ['tool_result', 'tool-result', 'function_call_output'].includes(String(object(part).type)))) return;
  return user;
}

/** Project IDs, role and source metadata only; task text is never normalized or returned. */
export function userIdentity(value: unknown, agentType = 'antigravity-cli'): UserIdentity | undefined {
  const raw = object(value), message = object(raw.message), payload = object(raw.payload), user = nativeUser(value, agentType);
  if (!user) return;
  const id = textField(raw, 'uuid', 'id', 'message_id', 'messageId') ?? textField(message, 'id') ?? textField(payload, 'id');
  const nativeTurnId = agentType === 'qwenwork-cn'
    ? (textField(raw, 'promptId') && textField(raw, 'uuid') ? `qwenwork-cn:user:${raw.uuid}` : undefined)
    : textField(raw, 'turn_id', 'prompt_id', 'generation_id', 'turnId') ?? textField(payload, 'turn_id')
    ?? (id ? `antigravity:user:${id}` : undefined);
  if (!nativeTurnId) return;
  return { nativeTurnId };
}

// Hosts without a submitted prompt expose the current user only in the native file.
// Keep one verified line, not a replay of tool results and previous conversations.
export async function readSubmission(path: string, nativeSessionId: string, agentType: string) {
  const line = await latestUserLine(path, nativeSessionId, agentType);
  if (!line) return;
  const submission = transcriptRows([line], agentType+':'+nativeSessionId);
  return (await submission.next()).value;
}

/** The Hook supplies the exact source path; no recency discovery or body cache is used. */
export async function readUserIdentity(path: string, nativeSessionId: string, agentType = 'antigravity-cli'): Promise<UserIdentity | undefined> {
  const line = await latestUserLine(path, nativeSessionId, agentType);
  return line ? userIdentity(JSON.parse(line), agentType) : undefined;
}

async function latestUserLine(path: string, nativeSessionId: string, agentType: string) {
  const stream = createReadStream(path, { encoding: 'utf8' });
  const lines = createInterface({ input: stream, crlfDelay: Infinity });
  let latest: string | undefined;
  try {
    for await (const line of lines) {
      if (!line.trim()) continue;
      const raw = object(JSON.parse(line)), payload = object(raw.payload);
      const headerId = raw.type === 'session' ? textField(raw, 'id', 'session_id')
        : raw.type === 'session_meta' ? textField(payload, 'id', 'session_id') : undefined;
      if (headerId && headerId !== nativeSessionId) return;
      if (agentType === 'qwenwork-cn' && raw.sessionId !== nativeSessionId) return;
      // An unidentifiable newer user invalidates older candidates; no recency guess.
      if (nativeUser(raw, agentType)) latest = userIdentity(raw, agentType) ? line : undefined;
    }
    return latest;
  } finally { lines.close(); stream.destroy(); }
}
