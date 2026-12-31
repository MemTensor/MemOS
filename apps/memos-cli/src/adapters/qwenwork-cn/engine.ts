import { encoded } from '../_shared/tool-result.ts';
import { object, textField } from '../_shared/transcript.ts';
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
  if(!qwenWorkSession(raw,event.nativeSessionId)||typeof raw.uuid!=='string'||owners.has(raw.uuid))return [];
  const internal=internalQwenWorkRecord(raw);
  const user=!internal&&raw.type==='user'&&raw.provenance==='real_user';
  const owner=user?raw.uuid:typeof raw.parentUuid==='string'?owners.get(raw.parentUuid):undefined;
  if(!owner)continue;
  owners.set(raw.uuid,owner);
  // Text-only turns have no tool ID. The engine links its API response to the
  // submitted prompt through the same UUID chain used for tool calls.
  const payload=object(raw.systemPayload);
  if(!callId&&event.nativeTurnId&&raw.type==='system'&&raw.subtype==='ui_telemetry'){
   const response=object(payload.uiEvent);
   if(response['event.name']==='qwen-code.api_response'&&!response.subagent_id&&response.prompt_id===event.nativeTurnId){
    if(knownUser&&knownUser!==owner)return [];
    knownUser=owner;
   }
  }
  // Internal nodes carry ancestry for the next answer, never task content.
  if(internal||!Array.isArray(parts))continue;
  const content=user&&typeof payload.displayText==='string'?payload.displayText:parts.filter(p=>!p.thought&&typeof p.text==='string').map(p=>p.text).join('\n');
  const base={...record,nativeTurnId:event.nativeTurnId,sourceId:'qwenwork-cn:'+event.nativeSessionId+':'+raw.uuid};
  if(user)result.push({...base,message:{role:'user',content,id:raw.uuid}});
  if(raw.type==='assistant'){
   const calls=parts.flatMap(p=>p.functionCall?.id?[p.functionCall]:[]);
   if(callId&&calls.some(c=>c.id===callId))matches.push(owner);
   if(content||calls.length)result.push({...base,message:{role:'assistant',content,id:raw.uuid,...calls.length?{tool_calls:calls.map(c=>({id:c.id,type:'function',function:{name:c.name,arguments:JSON.stringify(c.args)}}))}:{}}});
  }
  if(raw.type==='tool_result')for(const {functionResponse:response} of parts){
   if(!response?.id)continue;
   const detail=object(raw.toolCallResult);
   const state=detail.callId===response.id
    ? Object.fromEntries(['status','executionStatus','errorType'].filter(k=>typeof detail[k]==='string').map(k=>[k,detail[k]]))
    : {};
   const body=Object.keys(state).length?{response:response.response,...state}:response.response;
   result.push({...base,sourceId:base.sourceId+':'+response.id,message:{role:'tool',tool_call_id:response.id,content:JSON.stringify(body)}});
  }
 }
 const owner=callId?matches.length===1?matches[0]:undefined:knownUser;
 if(!owner||knownUser&&knownUser!==owner)return [];
 return result.filter(r=>owners.get(String(object(r.raw).uuid))===owner);
}

export function internalQwenWorkRecord(raw: Record<string,unknown>) {
 const update = object(raw.update ?? object(raw.params).update);
 return raw.isCompactSummary === true || raw.type === 'system' && raw.subtype === 'compact_boundary'
   || ['compaction_update','compaction_summary_chunk'].includes(String(update.sessionUpdate ?? raw.type));
}

export function qwenWorkUserId(raw:Record<string,unknown>) {
 if(textField(raw,'promptId') && textField(raw,'uuid'))return `qwenwork-cn:user:${raw.uuid}`;
}

export function qwenWorkToolResult(raw:Record<string,unknown>,body:string) {
  if(raw.type!=='tool_result')return;
  const value=encoded(body);
  if(typeof value==='string')return value;
}

export function qwenWorkSession(raw:Record<string,unknown>,session:string) {
 return raw.sessionId===session;
}
