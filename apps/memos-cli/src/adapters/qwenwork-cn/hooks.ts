import { homedir } from 'node:os';
import { join } from 'node:path';
import type { AgentEvent } from '../types.ts';
import type { CreateContextRequest, CreateIdentity } from '../_shared/create-context.ts';
import { normalizeTaskTrace } from '../_shared/task-trace.ts';
import { object, textField } from '../_shared/transcript.ts';
import { readSubmission, readUserIdentity, userIdentity } from '../_shared/user-identity.ts';
import { engineTurn } from './engine.ts';

// The bundled engine submits before the file exists. The desktop launcher
// identifies its submission by the UUID already written to the transcript.
export function qwenWorkSubmission(raw:Record<string,unknown>) {
  if (engineTurn(raw)) return textField(raw,'submitted_prompt') ?? '';
}

export async function prepareQwenWorkHook(raw:Record<string,unknown>, identity:CreateIdentity,
  env:NodeJS.ProcessEnv, createRequest?:CreateContextRequest) {
  if (identity.event==='session-start' || identity.event==='session-end') return {raw};
  const submitted=qwenWorkSubmission(raw);
  if (submitted!==undefined) return identity.event==='turn-start' && !submitted ? undefined : {raw};
  const path=textField(raw,'transcript_path','transcriptPath');
  const file=path?.startsWith('~/') ? join(env.HOME??homedir(),path.slice(2)) : path;
  const submission=file && identity.event==='turn-start'
    ? await readSubmission(file,identity.nativeSessionId,identity.agentType).catch(()=>undefined) : undefined;
  const user=identity.event==='turn-start' ? userIdentity(submission?.raw,identity.agentType)
    : file ? await readUserIdentity(file,identity.nativeSessionId,identity.agentType).catch(()=>undefined) : undefined;
  if (!user) {
    // Invalidate the previous launcher's authorization on a failed submission.
    if (identity.event==='turn-start') await createRequest?.({...identity,event:'turn-end'}).catch(()=>undefined);
    throw new Error('QwenWork current submission identity unavailable');
  }
  return {raw:{...raw,turn_id:user.nativeTurnId},submission};
}

export function qwenWorkHook(event:AgentEvent) {
  const {agentType,nativeSessionId,nativeTurnId,records=[]}=event;
  if (records.some(record=>object(record.raw).sessionId!==nativeSessionId)) throw new Error('QwenWork transcript session mismatch');
  if (event.event==='turn-start' && !engineTurn(event.raw)) {
    const user=records.findLast(record=>normalizeTaskTrace(agentType,record)?.message?.role==='user');
    const identity=user&&userIdentity(user.raw,agentType);
    if (!identity || nativeTurnId && nativeTurnId!==identity.nativeTurnId) throw new Error('QwenWork current submission identity unavailable');
    event.nativeTurnId=identity.nativeTurnId;
    delete event.turnKey;
  }
  return event;
}
