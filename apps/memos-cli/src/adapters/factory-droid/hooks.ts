import { isAnswer } from '../_shared/message-content.ts';
import type { AgentEvent } from '../types.ts';
import { object, textField } from '../_shared/transcript.ts';

export function internalDroidRecord(raw:Record<string,unknown>) {
 if(raw.type==='compaction_state'||raw.type==='session_compacted')return true;
 const message=object(raw.message);
 if(message.role!=='user'||(message.systemNotice!==true&&message.visibility!=='llm_only'))return false;
 // Tool results also use the user role and may be visible only to the model.
 return !Array.isArray(message.content)||!message.content.some(part=>object(part).type==='tool_result');
}

export function droidHook(event:AgentEvent,name:string) {
 // Droid exposes the submitted message ID on the hook and the same ID on
 // the native user row. Stop's message_id, however, belongs to the reply.
 for(const record of event.records??[]){
  const row=object(record.raw),message=object(row.message);
  if(row.type==='session_start'&&row.id&&row.id!==event.nativeSessionId)throw new Error('Droid transcript session mismatch');
  if(!event.nativeTurnId&&row.type==='message'&&message.role==='user'&&typeof row.id==='string'&&row.id
    &&!(Array.isArray(message.content)&&message.content.every(p=>object(p).type==='tool_result')))
   record.nativeTurnId??='UserPromptSubmit:'+row.id;
 }
 const parent=textField(object(event.raw),'calling_session_id');
 if(parent?.trim()&&parent!==event.nativeSessionId){
  event.parentNativeSessionId=parent;
  if(name==='SubagentStop')event.event='turn-end';
 }
}

export function droidMessageId(raw:Record<string,unknown>) {
 return textField(raw,'message_id');
}

export function droidAnswerTurn(event:AgentEvent) {
 const id=droidMessageId(object(event.raw));
 if(id)return event.records?.find(r=>object(r.raw).id===id&&r.message&&isAnswer(r.message))?.nativeTurnId;
}
