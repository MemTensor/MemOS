import { randomUUID } from 'node:crypto';
import type { AgentEvent } from '../types.ts';
import { object, textField } from './transcript.ts';
import { uploadMessages } from './message-content.ts';

// A completion proves that the operation ran, but cannot date its start.
// Use the same source ID for the earlier pre-hook and a reconstructed call.
export function toolHook(event:AgentEvent,name:string,raw:Record<string,unknown>) {
 if(!['PreToolUse','PostToolUse','PostToolUseFailure'].includes(name))return;
 const id=textField(raw,'tool_use_id','toolUseId','tool_call_id');
 if(!id&&name==='PreToolUse')return;
 const {nativeSessionId,nativeTurnId,records=[]}=event;
 const tool=textField(raw,'tool_name','toolName'),args=raw.tool_input??raw.toolInput;
 const start=name==='PreToolUse';
 const existing=records.flatMap(r=>r.message?uploadMessages(r.message):[]);
 if(id&&tool&&!existing.some(m=>m.tool_calls?.some(c=>object(c).id===id))){
  records.push({sourceId:`hook:${nativeSessionId}:tool-call:${id}`,nativeTurnId,raw:start?raw:{},
   message:{role:'assistant',content:'',tool_calls:[{id,type:'function',function:{name:tool,arguments:typeof args==='string'?args:JSON.stringify(args)}}]}});
 }
 if(!start&&(!id||!existing.some(m=>m.role==='tool'&&m.tool_call_id===id))){
  const key=id??textField(raw,'event_id','message_id','messageId')??raw.timestamp??randomUUID();
  const body=raw.tool_response??raw.toolResult??raw.tool_output??raw.error_message??raw.error??'';
  records.push({sourceId:`hook:${nativeSessionId}:tool-result:${key}`,nativeTurnId,raw,
   message:{role:'tool',content:typeof body==='string'?body:JSON.stringify(body),tool_call_id:id,
    ...(tool?{name:tool}:{}),...(name==='PostToolUseFailure'?{isError:true}:{})}});
 }
 return true;
}
