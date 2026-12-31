import { antigravityUserId } from '../antigravity-cli/hooks.ts';
import { qwenWorkSession, qwenWorkUserId } from '../qwenwork-cn/engine.ts';
import { createReadStream } from 'node:fs';
import { createInterface } from 'node:readline';
import { object, textField } from './transcript.ts';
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
export function userIdentity(value: unknown, agentType: string): UserIdentity | undefined {
  if (!nativeUser(value,agentType)) return;
  const raw = object(value);
  const nativeTurnId = agentType === 'qwenwork-cn' ? qwenWorkUserId(raw)
    : agentType === 'antigravity-cli' ? antigravityUserId(raw) : undefined;
  if (!nativeTurnId) return;
  return { nativeTurnId };
}

/** The Hook supplies the exact source path; no recency discovery or body cache is used. */
export async function readUserIdentity(path: string, nativeSessionId: string, agentType: string): Promise<UserIdentity | undefined> {
  const stream = createReadStream(path, { encoding: 'utf8' });
  const lines = createInterface({ input: stream, crlfDelay: Infinity });
  let latest: UserIdentity | undefined;
  try {
    for await (const line of lines) {
      if (!line.trim()) continue;
      const raw = object(JSON.parse(line)), payload = object(raw.payload);
      const headerId = raw.type === 'session' ? textField(raw, 'id', 'session_id')
        : raw.type === 'session_meta' ? textField(payload, 'id', 'session_id') : undefined;
      if (headerId && headerId !== nativeSessionId) return;
      if (agentType === 'qwenwork-cn' && !qwenWorkSession(raw,nativeSessionId)) return;
      // An unidentifiable newer user invalidates older candidates; no recency guess.
      if (nativeUser(raw, agentType)) latest = userIdentity(raw, agentType);
    }
    return latest;
  } finally { lines.close(); stream.destroy(); }
}
