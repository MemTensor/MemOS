import type { AgentEvent } from '../types.ts';
import { boundaryMirror, mirrorText } from '../_shared/hook-messages.ts';
import { isInjected } from '../_shared/task-trace.ts';
import { toolHook } from '../_shared/tool-hook.ts';
import { object, textField } from '../_shared/transcript.ts';
import { zcodeTurn } from './source-time.ts';

export function zcodeHook(event:AgentEvent,name:string,env:NodeJS.ProcessEnv) {
 const raw=object(event.raw),records=event.records!;
 if(name==='UserPromptSubmit'||name==='Stop'){
  const role=name==='UserPromptSubmit'?'user':'assistant';
  const content=role==='user'?textField(raw,'submitted_prompt','prompt'):textField(raw,'last_assistant_message','responseText');
  const latest=records.findLast(r=>r.message?.role===role);
  if(boundaryMirror(event,latest,content))return true;

  // The desktop also exports a single anonymous text envelope for this callback.
  if(content&&records.length===1&&latest?.message&&Object.keys(object(latest.raw)).length===1
     &&Object.keys(latest.message).length===2&&Array.isArray(latest.message.content)
     &&mirrorText('zcode',latest.message)===content)records.pop();

  if([raw,object(raw.message),object(raw.payload),object(raw.data)].some(isInjected))return true;
  const {nativeSessionId:session,nativeTurnId:turn}=event;
  const id=textField(raw,'message_id','messageId');
  const key=turn??textField(raw,'event_id')??id??textField(raw,'traceId')??raw.timestamp;
  if(key==null)return; // Leave a completely unkeyed legacy callback to the common Hook reader.
  const anchored=turn&&(raw.turnId??raw.turn_id)===turn&&(raw.turn_id??turn)===turn&&(raw.sessionId??session)===session;
  const native=anchored?zcodeTurn(env.HOME,session,turn):undefined;

  // Submit precedes the database write. Stop repeats this same user source
  // with the native time. The callback clock can identify a receipt only.
  const add=(speaker:'user'|'assistant',text:string,messageId?:string)=>{
   const source=native?.[speaker];
   const time=source?.text===text&&(!messageId||messageId===source.id)?source.time:undefined;
   const identity=turn&&speaker==='assistant'&&messageId?[turn,messageId]:key;
   records.push({sourceId:`zcode:${JSON.stringify([session,identity,speaker])}`,nativeTurnId:turn??event.turnKey,
    raw:{hook_event_name:name,createdAt:raw.createdAt,turnId:turn},
    message:{role:speaker,content:text,...(time?{chat_time:time}:{})}});
  };
  if(role==='assistant'&&native?.user?.text&&!records.some(r=>r.message?.role==='user'))add('user',native.user.text);
  if(content)add(role,content,id);
  return true;
 }
 if(name==='PostToolUseFailure'){
  const code=object(raw.error_details).code;
  raw.tool_response={error:raw.error??raw.error_message,...(typeof code==='string'||typeof code==='number'?{error_details:{code}}:{}),
   ...(typeof raw.is_interrupt==='boolean'?{is_interrupt:raw.is_interrupt}:{})};
 }
 return toolHook(event,name,raw);
}
