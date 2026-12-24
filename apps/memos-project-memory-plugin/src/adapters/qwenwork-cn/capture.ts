import type { AgentEvent, TraceInput } from '../types.ts';
import type { Store } from '../../storage/store.ts';
import { isInternalTranscriptRecord, normalizeTaskTrace } from '../_shared/task-trace.ts';
import { object } from '../_shared/transcript.ts';
import {engineRecords,engineTurn} from './engine.ts';
import { userIdentity } from '../_shared/user-identity.ts';

/** Only observed submissions establish turns. Stop continuations and pre-install logs do not. */
export function qwenworkRecords(store: Store, event: AgentEvent, recovering=false): TraceInput[] {
  const known = new Set(store.rows('SELECT t.nativeKey FROM turns t JOIN sessions s ON s.id=t.sessionId WHERE s.agentType=? AND s.nativeSessionId=?',
    event.agentType, event.nativeSessionId).map(row => String(row.nativeKey)));
  if (event.event === 'turn-start' && event.nativeTurnId) known.add(event.nativeTurnId);
  const turn=engineTurn(event.raw);
  if(turn&&event.nativeTurnId===turn){
    if(!known.has(turn))return [];
    const user=store.row(`SELECT json_extract(t.raw,'$.uuid') AS uuid FROM traces t JOIN sessions s ON s.id=t.sessionId
      JOIN turns u ON u.id=t.conversationId WHERE s.agentType=? AND s.nativeSessionId=? AND u.nativeKey=turn_key(?) AND json_extract(t.message,'$.role')='user'`,
      event.agentType,event.nativeSessionId,turn);
    if (recovering && object(event.raw).engineResolved===true)
      return (event.records ?? []).filter(record=>record.nativeTurnId===turn && !isInternalTranscriptRecord(event.agentType, object(record.raw)));
    return engineRecords(event,typeof user?.uuid==='string'?user.uuid:undefined);
  }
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
