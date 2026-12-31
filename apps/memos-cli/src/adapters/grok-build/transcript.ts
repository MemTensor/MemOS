import { resolve, sep } from 'node:path';
import type { AgentEvent, Message, TraceInput } from '../types.ts';
import { object, textField } from '../_shared/transcript.ts';

export function grokTranscript(event:AgentEvent) {
 const calls=new Map<string,TraceInput>(),results=new Map<string,TraceInput>();
 const outputs=new Map<string,unknown>();
 const records=event.records!;
 let kept=0,turn='';
 for(const record of records){
  const raw=object(record.raw),update=object(raw.update??object(raw.params).update);
  record.message ??= grokMessage(raw);
  if(record.message?.role==='user'&&(!Array.isArray(record.message.content)||record.message.content.some(p=>object(p).type!=='tool_result'))){
   turn=record.nativeTurnId??record.sourceId;
  }else if(record.nativeTurnId)turn=record.nativeTurnId;
  if(update.sessionUpdate==='tool_call'||update.sessionUpdate==='tool_call_update'){
   const id=textField(update,'toolCallId');
   if(!id)continue;
   const key=JSON.stringify([turn,id]);
   const previous=calls.get(key);
   if(update.sessionUpdate==='tool_call'&&!previous){
    const call={id,type:'function',function:{name:update.title,arguments:JSON.stringify(update.rawInput)}};
    const source={...record,sourceId:`hook:${event.nativeSessionId}:tool-call:${key}`,message:{role:'assistant',content:'',tool_calls:[call]}};
    calls.set(key,source);records[kept++]=source;
   }else if(previous&&update.rawInput!==undefined){
    const fn=object(object(previous.message?.tool_calls?.[0]).function);
    fn.arguments=JSON.stringify(update.rawInput);
   }
   // ACP sends changed fields only. A later snapshot replaces the previous one,
   // while a status-only update keeps the last output for this turn and call.
   const changed=update.rawOutput??update.content;
   if(changed!=null)outputs.set(key,changed);
   const terminal=update.status==='completed'||update.status==='failed';
   const result=results.get(key);
   if(!terminal&&(!result||update.status!=null||changed==null))continue;
   const output=outputs.get(key)??'';
   const content=typeof output==='string'?output:JSON.stringify(output);
   const failed=terminal?update.status==='failed':result?.message?.isError===true;
   const message={role:'tool',tool_call_id:id,content,...(failed?{isError:true}:{})};
   if(result){
    if(result.message?.content===content&&(result.message.isError===true)===failed)continue;
    // Keep the original position and source ID, but date an amended terminal
    // result from the corresponding native event. Progress is never a clock.
    if(terminal)result.raw=record.raw;
    result.message=message;
    continue;
   }
   record.message=message;
   record.sourceId=`hook:${event.nativeSessionId}:tool-result:${key}`;
   results.set(key,record);
  }else if(record.message?.role==='assistant'&&Array.isArray(record.message.content)){
   const content=record.message.content.filter(part=>{
    const block=object(part),id=textField(block,'id');
    if(block.type!=='tool_use'||!id)return true;
    const key=JSON.stringify([turn,id]);
    if(calls.has(key))return false;
    calls.set(key,record);return true;
   });
   if(!content.length&&!record.message.tool_calls?.length)continue;
   record.message={...record.message,content};
  }
  records[kept++]=record;
 }
 records.length=kept;
}

export function internalGrokRecord(raw: Record<string,unknown>) {
 return raw.type === 'system' && raw.subtype === 'compact_boundary';
}

export function grokUserText(content:string) {
 return /^<user_query>\r?\n?([\s\S]*?)\r?\n?<\/user_query>$/.exec(content)?.[1]??content;
}

export function grokMessage(row:Record<string,unknown>): Message | undefined {
  // ACP transcript source (Grok): preserve structured content, do not flatten media.
  const update = object(row.update ?? object(row.params).update);
  if (update.sessionUpdate === 'user_message_chunk' || update.sessionUpdate === 'agent_message_chunk') return {role:update.sessionUpdate==='user_message_chunk'?'user':'assistant',content:[update.content]};
  if (update.sessionUpdate === 'tool_call' || update.sessionUpdate === 'tool_call_update') return {role:'tool',content:typeof update.content==='string'?update.content:JSON.stringify(update),tool_call_id:update.toolCallId};
}

export function grokHookOwner(raw:Record<string,unknown>,env:NodeJS.ProcessEnv,session:string|undefined) {
 if((session&&env.GROK_SESSION_ID===session)||(raw.workspaceRoot&&raw.sessionId&&raw.hookEventName&&raw.hook_event_name))return true;
 return [raw.transcriptPath,raw.transcript_path].some(path=>{
  if(typeof path!=='string')return false;
  const file=resolve(path);
  return /\/\.grok\/(?:agent-host|sessions)\//.test(file)||!!env.GROK_HOME&&file.startsWith(resolve(env.GROK_HOME)+sep);
 });
}

export function grokSessionMismatch(session:string|undefined,env:NodeJS.ProcessEnv) {
 return !!env.GROK_SESSION_ID&&env.GROK_SESSION_ID!==session;
}
