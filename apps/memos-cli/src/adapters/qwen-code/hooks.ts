import { createHash } from 'node:crypto';
import { nativeConversation } from '../_shared/hook-messages.ts';
import type { AgentEvent, Message, TraceInput } from '../types.ts';
import { messagePart, object, textField } from '../_shared/transcript.ts';
import { toolHook } from '../_shared/tool-hook.ts';

function parts(record:TraceInput,session:string):TraceInput[] {
 const row=object(record.raw),message=object(row.message);
 if(row.sessionId&&row.sessionId!==session)throw new Error('Qwen transcript session mismatch');
 if(row.type==='system'&&row.subtype==='permission_context_snapshot')return [];
 if(!Array.isArray(message.parts)||!['model','user','function'].includes(String(message.role)))return [record];
 const response=message.parts.some(p=>object(p).functionResponse);
 const role=message.role==='model'?'assistant':response?'tool':'user';
 const parent:Message={role,content:'',id:textField(message,'id')??textField(row,'id','uuid')};
 const records:TraceInput[]=[];
 const add=(body:Message,sourceId:string)=>{
  const part=message.parts as unknown[];
  records.push({...record,sourceId,message:part.length>1?messagePart(body,records.length,parent):{...parent,...body}});
 };
 const payload=object(row.systemPayload);
 if(role==='user'&&row.provenance==='real_user'&&typeof payload.displayText==='string'&&typeof payload.hookContext==='string'){
  add({role,content:payload.displayText},record.sourceId+':text:0');
  return records;
 }
 for(const part of message.parts.map(object)){
  if(part.thought===true)continue;
  const call=object(part.functionCall),result=object(part.functionResponse);
  if(typeof part.text==='string'&&part.text.trim()){
   add({role,content:part.text},record.sourceId+':text:'+records.length);
  }else if(call.name){
   add({role:'assistant',content:[{type:'tool_use',id:call.id,name:call.name,input:call.args}]},
    call.id?`hook:${session}:tool-call:${call.id}`:record.sourceId+':call:'+records.length);
  }else if(part.functionResponse){
   add({role:'tool',tool_call_id:result.id,content:[{type:'tool_result',tool_use_id:result.id,content:result.response,
    ...(object(result.response).error?{is_error:true}:{})}]},
    result.id?`hook:${session}:tool-result:${result.id}`:record.sourceId+':result:'+records.length);
  }
 }
 return records;
}

export function qwenHook(event:AgentEvent,name:string) {
 const records=event.records!,raw=object(event.raw);
 const transcript=records.flatMap(record=>parts(record,event.nativeSessionId));
 records.length=0;
 for(const record of transcript)records.push(record);
 if(name==='MessageDisplay'&&nativeConversation(event))return true;
 if(toolHook(event,name,raw))return true;
}

export function internalQwenRecord(raw: Record<string,unknown>) {
 return raw.type === 'system' && raw.subtype === 'chat_compression';
}

export function qwenPromptId(raw:Record<string,unknown>) {
 return textField(raw,'prompt_id','promptId');
}

export function qwenDisplayKey(name:string,raw:Record<string,unknown>,key:string) {
 if(name!=='MessageDisplay')return key;
 return key+':'+createHash('sha256').update(JSON.stringify({...raw,createdAt:undefined})).digest('hex');
}
