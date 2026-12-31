import type { AgentEvent, TraceInput } from '../types.ts';
import { object, textField } from '../_shared/transcript.ts';
import { toolHook } from '../_shared/tool-hook.ts';

export function dcodeTranscriptPath(raw: Record<string, unknown>, name: string) {
  // The ordinary transcript_path always belongs to the parent thread.
  if (name === 'SubagentStart') return;
  if (name === 'SubagentStop' || raw.agent_id) return textField(raw,'agent_id') ? textField(raw,'agent_transcript_path') : undefined;
  return textField(raw,'transcript_path','transcriptPath');
}

export function dcodeHook(event: AgentEvent, name: string) {
  const raw = object(event.raw), records = event.records!;
  const thread = event.nativeSessionId, agent = textField(raw,'agent_id');
  const boundary = name === 'SubagentStart' || name === 'SubagentStop';
  if (boundary || agent) {
    if (!agent?.trim() || agent === thread) {
      records.length = 0;
      event.event = 'trace-available';
      return true;
    }
    event.parentNativeSessionId = thread;
    event.nativeSessionId = agent;
    if (boundary) event.event = name === 'SubagentStart' ? 'session-start' : 'session-end';
  }
  let kept = 0;
  for (const record of records) {
    const row = object(record.raw);
    if (agent ? row.thread_id !== thread || row.agent_id !== agent : row.agent_id || row.thread_id && row.thread_id !== thread) continue;
    // In transcript schema 1, record_id and message_id identify the ToolMessage,
    // never the invocation. Its unkeyed copy cannot be paired by name or text.
    if (row.schema_version === 1 && row.role === 'tool' && !row.tool_call_id) continue;
    records[kept++] = record;
  }
  records.length = kept;
  if (boundary) return true;
  return toolHook(event,name,raw);
}

export function internalDcodeRecord(raw: Record<string,unknown>) {
  return object(object(raw.message).additional_kwargs ?? raw.additional_kwargs).lc_source === 'summarization';
}

export function dcodePromptId(raw:Record<string,unknown>) {
  return textField(raw,'prompt_id');
}

// Schema 1 records carry a thread sequence but no Hook prompt ID. A delayed
// receipt must stay on the original slice even when later prompts exist.
export function recoverDcodeTurn(event:AgentEvent, records:TraceInput[], key:string) {
  const before=event.records??[];
  const anchor=before.find(r=>r.message?.role==='user'&&r.nativeTurnId===key);
  const prior=anchor??before.findLast(r=>r.message?.role==='user');
  const index=prior?records.findIndex(r=>r.sourceId===prior.sourceId):-1;
  if(prior&&index<0)return;
  const start=anchor?index:records.findIndex((r,i)=>i>index&&r.message?.role==='user');
  if(start<0)return;
  const next=records.findIndex((r,i)=>i>start&&r.message?.role==='user');
  if(!anchor&&next>=0)return;
  return records.slice(start,next<0?undefined:next).map(r=>({...r,nativeTurnId:key}));
}

// A schema-1 prompt has no callback ID on its native message.
export function dcodeCurrentPrompt(latest:TraceInput|undefined) {
  return latest?.message?.role==='user';
}
