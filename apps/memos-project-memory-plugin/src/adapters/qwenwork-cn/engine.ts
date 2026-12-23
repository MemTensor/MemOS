import { isInternalTranscriptRecord } from '../_shared/task-trace.ts';
import { object } from '../_shared/transcript.ts';
import type { AgentEvent, TraceInput } from '../types.ts';

/** The bundled Qwen engine emits one scoped prompt ID across each user submission and its tools. */
export function engineTurn(input:unknown){
 const raw=object(input),prefix=raw.session_id+'########';
 if(!raw.agent_id&&typeof raw.session_id==='string'&&raw.session_id&&typeof raw.prompt_id==='string'
    &&raw.prompt_id.startsWith(prefix)&&/^\d+$/.test(raw.prompt_id.slice(prefix.length)))return raw.prompt_id as string;
}

/** Join native model call IDs to the user by parent UUID, including intervening system rows. */
export function engineRecords(event:AgentEvent,knownUser?:string):TraceInput[]{
 const records=event.records??[],callId=object(event.raw).tool_call_id;
 const owners=new Map<string,string>(),result:TraceInput[]=[],matches:string[]=[];
 for(const record of records){
  const raw=object(record.raw),parts=object(raw.message).parts;
  if(raw.sessionId!==event.nativeSessionId||typeof raw.uuid!=='string'||owners.has(raw.uuid))return [];
  const internal=isInternalTranscriptRecord('qwenwork-cn',raw);
  const user=!internal&&raw.type==='user'&&raw.provenance==='real_user';
  const owner=user?raw.uuid:typeof raw.parentUuid==='string'?owners.get(raw.parentUuid):undefined;
  if(!owner)continue;
  owners.set(raw.uuid,owner);
  // Internal nodes carry ancestry for the next answer, never task content.
  if(internal||!Array.isArray(parts))continue;
  const content=parts.filter(p=>!p.thought&&typeof p.text==='string').map(p=>p.text).join('\n');
  const base={...record,nativeTurnId:event.nativeTurnId,sourceId:'qwenwork-cn:'+event.nativeSessionId+':'+raw.uuid};
  if(user)result.push({...base,message:{role:'user',content,id:raw.uuid}});
  if(raw.type==='assistant'){
   const calls=parts.flatMap(p=>p.functionCall?.id?[p.functionCall]:[]);
   if(callId&&calls.some(c=>c.id===callId))matches.push(owner);
   if(content||calls.length)result.push({...base,message:{role:'assistant',content,id:raw.uuid,...calls.length?{tool_calls:calls.map(c=>({id:c.id,type:'function',function:{name:c.name,arguments:JSON.stringify(c.args)}}))}:{}}});
  }
  if(raw.type==='tool_result')for(const {functionResponse:response} of parts){
   if(response?.id)result.push({...base,sourceId:base.sourceId+':'+response.id,message:{role:'tool',tool_call_id:response.id,content:JSON.stringify(response.response)}});
  }
 }
 const owner=callId?matches.length===1?matches[0]:undefined:knownUser;
 if(!owner||knownUser&&knownUser!==owner)return [];
 return result.filter(r=>owners.get(String(object(r.raw).uuid))===owner);
}
