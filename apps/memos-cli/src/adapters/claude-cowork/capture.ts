import { normalizeTaskTrace } from '../_shared/task-trace.ts';
import { stripImages } from '../_shared/image-content.ts';
import { object, textField, transcriptLines, transcriptRows } from '../_shared/transcript.ts';
import type { TraceInput } from '../types.ts';
import { currentSession, safeTranscript, sessions, type Session, type Source } from './projects.ts';
import { profile } from './profile.ts';

type Turn = { key: string; records: TraceInput[]; completedAt?: string };

// The audit log repeats transcript messages. Use only the verified main JSONL.
export async function* turns(session: Session): AsyncGenerator<Turn> {
  if (!await safeTranscript(session)) return;
  let turn: Turn | undefined;
  const seen = new Set<string>();
  for await (const record of transcriptRows(transcriptLines(session.path), session.nativeSessionId)) {
    const raw = object(record.raw);
    if (raw.type !== 'user' && raw.type !== 'assistant') continue;
    if (raw.sessionId !== session.cliSessionId || raw.entrypoint !== 'local-agent') continue;
    if (raw.isSidechain || raw.isMeta || raw.isCompactSummary || raw.isApiErrorMessage) continue;
    const sourceId = textField(raw, 'uuid') ?? record.sourceId;
    if (seen.has(sourceId)) continue;
    seen.add(sourceId);
    const normalized = normalizeTaskTrace(profile.agentId, {...record, sourceId});
    if (!normalized?.message) continue;
    const {role, chat_time} = normalized.message;
    if (role === 'user') {
      if (turn) yield turn;
      turn = {key: textField(raw, 'promptId', 'turnPromptId') ?? sourceId, records: []};
    }
    if (!turn) continue;
    turn.records.push({...stripImages(normalized), nativeTurnId: turn.key});
    const stop = object(raw.message).stop_reason;
    turn.completedAt = role === 'assistant' && (stop === 'end_turn' || stop === 'stop_sequence' || stop === 'stop') ? chat_time : undefined;
  }
  if (turn) yield turn;
}

export async function* sources(root: string | undefined, home?: string) {
  for await (const session of sessions(home)) {
    if ((!root || session.cwd === root) && await safeTranscript(session)) yield session;
  }
}

export async function* history(source: Source, cutoff: string, home?: string) {
  const session = await currentSession(source, home);
  if (!session) return;
  for await (const {key, records, completedAt} of turns(session)) {
    if (!completedAt || completedAt > cutoff || records.some(r => !r.message?.chat_time || r.message.chat_time > cutoff)) continue;
    yield {key, records, completedAt};
  }
}
