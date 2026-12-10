import type { AgentEvent, TraceInput } from '../types.ts';
import type { Store } from '../../storage/store.ts';
import { normalizeTaskTrace } from '../_shared/task-trace.ts';
import { object } from '../_shared/transcript.ts';
import { userIdentity } from '../_shared/user-identity.ts';

/** Only observed submissions establish turns. Stop continuations and pre-install logs do not. */
export function qwenworkRecords(store: Store, event: AgentEvent): TraceInput[] {
  const known = new Set(store.rows('SELECT t.nativeKey FROM turns t JOIN sessions s ON s.id=t.sessionId WHERE s.agentType=? AND s.nativeSessionId=?',
    event.agentType, event.nativeSessionId).map(row => String(row.nativeKey)));
  if (event.event === 'turn-start' && event.nativeTurnId) known.add(event.nativeTurnId);
  const lastSubmission = (event.records ?? []).findLastIndex(record => known.has(userIdentity(record.raw, event.agentType)?.nativeTurnId ?? ''));
  let key: string | undefined;
  const records: TraceInput[] = [];
  for (const [index, record] of (event.records ?? []).entries()) {
    const message = normalizeTaskTrace(event.agentType, record)?.message;
    if (!message) continue;
    if (message.role === 'user') {
      const identity = userIdentity(record.raw, event.agentType);
      if (!identity || !known.has(identity.nativeTurnId)) {
        // Only a recursive Stop proves that an unsubmitted user row is a host continuation.
        if (index < lastSubmission || object(event.raw).stop_hook_active !== true) key = undefined;
        continue;
      }
      key = identity.nativeTurnId;
    }
    if (key) records.push({ ...record, nativeTurnId: key });
  }
  if (event.event !== 'turn-start') {
    event.nativeTurnId = key;
    if (!key && event.event !== 'session-end') event.event = 'trace-available';
  }
  return records;
}
