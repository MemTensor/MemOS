import { isAbsolute } from 'node:path';
import { isAnswer } from '../_shared/message-content.ts';
import type { AgentEvent, Message, TraceInput } from '../types.ts';
import { object, textField } from '../_shared/transcript.ts';
import { toolHook } from '../_shared/tool-hook.ts';

// SessionStore writes execution items without a speaker. The item id identifies
// the row, whereas callId links the request to both the result and the hook.
function execution(row: Record<string, unknown>): Message | undefined {
  const id = textField(row,'callId'), name = textField(row,'name');
  if (!id) return;
  if (row.type === 'function_call' && name) {
    const args = typeof row.arguments === 'string' ? row.arguments : JSON.stringify(row.arguments);
    return {role:'assistant',content:'',tool_calls:[{id,type:'function',function:{name,arguments:args}}]};
  }
  if (row.type !== 'function_call_result') return;
  const output = object(row.output);
  const content = typeof row.output === 'string' ? row.output : typeof output.text === 'string' ? output.text : JSON.stringify(row.output);
  const failed = row.status === 'failed' || row.status === 'incomplete' || output.isError === true;
  return {role:'tool',tool_call_id:id,content:content ?? '',...(name ? {name} : {}),...(failed ? {isError:true} : {})};
}

export function codeBuddyHook(event: AgentEvent, name: string) {
  const raw = object(event.raw), id = textField(raw,'tool_use_id','call_id');
  for (const record of event.records ?? []) {
    const row = object(record.raw);
    if (row.sessionId && row.sessionId !== event.nativeSessionId) throw new Error('CodeBuddy transcript session mismatch');
    record.nativeTurnId ??= textField(object(row.providerData),'conversationRequestId');
    const m = record.message ??= execution(row);
    if (!m) continue;
    const block = Array.isArray(m.content) && m.content.length === 1 ? object(m.content[0]) : {};
    const call = m.tool_calls?.length === 1 && !m.content ? object(m.tool_calls[0]).id
      : block.type === 'tool_use' ? block.id : undefined;
    const result = block.type === 'tool_result' ? block.tool_use_id : m.role === 'tool' ? m.tool_call_id : undefined;
    if (typeof call === 'string' && call) record.sourceId = `hook:${event.nativeSessionId}:tool-call:${call}`;
    if (typeof result !== 'string' || !result) continue;
    record.sourceId = `hook:${event.nativeSessionId}:tool-result:${result}`;
    if (name !== 'PostToolUseFailure' || result !== id) continue;
    const body = block.type === 'tool_result' ? block.content : m.content;
    const content = raw.error && raw.error !== body ? body ? JSON.stringify({output:body,error:raw.error}) : raw.error : body;
    if (block.type === 'tool_result') m.content = [{...block,is_error:true,content}];
    else Object.assign(m,{isError:true,content});
  }
  return toolHook(event,name,{...raw,tool_use_id:id});
}

export function internalCodeBuddyRecord(raw: Record<string,unknown>) {
  const data = object(raw.providerData);
  if (data.startsNewUserRequest === true || data.isPtlRecovery || data.isMediaBodyRecovery) return false;
  const role = raw.role ?? object(raw.message).role;
  return role === 'user' && (data.isCompactInternal === true || data.isManualCompactCommand === true && data.startsNewUserRequest === false)
    || role === 'assistant' && data.isCompactInternal === true && data.isSummary === true;
}

export function codeBuddyGeneration(raw:Record<string,unknown>) {
  return textField(raw,'generation_id');
}

// SessionStore can keep stream progress on the envelope outside the message.
export function retainCodeBuddyProgress(input:TraceInput, receipt:TraceInput) {
  const status=object(input.raw).status;
  if (typeof status==='string') object(receipt.raw).status=status;
}

export function waitingForCodeBuddyAnswer(event: AgentEvent, last: TraceInput, text: string | undefined) {
  const status = object(last.raw).status ?? last.message?.status;
  if (status) return status !== 'completed';
  const final = textField(object(event.raw),'last_assistant_message','lastAssistantMessage');
  return !!final && text !== final;
}

// An early Stop can contain only a summary. When the transcript already had
// prose, keep the expected final text until the actual answer reaches disk.
export function codeBuddyReplay(event:AgentEvent,key:string) {
  if (event.event!=='turn-end' || event.records?.some(r=>r.nativeTurnId===key&&r.message&&isAnswer(r.message))) return event.raw;
  const {last_assistant_message,lastAssistantMessage,...locator}=object(event.raw);
  return locator;
}

// Both Tencent clients can omit the workspace on SessionStart.
export function buddyStartupDirectory(env:NodeJS.ProcessEnv) {
  const path=env.CODEBUDDY_PROJECT_DIR;
  return path && isAbsolute(path) ? path : undefined;
}

// The first prompt can race startup. Only submit owns that turn's recall.
export function codeBuddyStartupRecall(raw:Record<string,unknown>,recall?:string) {
 return raw.source==='startup'?'':recall;
}
