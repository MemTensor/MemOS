import { homedir } from 'node:os';
import { join } from 'node:path';
import type { CreateIdentity } from '../_shared/create-context.ts';
import { normalizeTaskTrace } from '../_shared/task-trace.ts';
import { readUserIdentity, userIdentity } from '../_shared/user-identity.ts';
import type { AgentEvent } from '../types.ts';
import { object, textField } from '../_shared/transcript.ts';
import { toolHook } from '../_shared/tool-hook.ts';

export function antigravityHook(event:AgentEvent,name:string) {
 const raw=object(event.raw),call=object(raw.toolCall);
 // Model invocations can repeat within a turn. Only a native prompt owns it.
 if(name==='PreInvocation'){
  const user=event.records!.findLast(record=>normalizeTaskTrace(event.agentType,record)?.message?.role==='user');
  if(user){event.event='turn-start';event.turnKey=userIdentity(user.raw,event.agentType)?.nativeTurnId??user.sourceId;}
  return true;
 }
 if(name==='Stop'){
  if(raw.terminationReason==='USER_CANCELED')raw.status='cancelled';
  else if(raw.terminationReason==='ERROR')raw.status='failed';
  else if(raw.fullyIdle===false||raw.continuationActive===true)event.event='trace-available';
 }
 if(name!=='PreToolUse'&&name!=='PostToolUse')return;
 const failed=!!raw.error;
 return toolHook(event,failed?'PostToolUseFailure':name,{...raw,tool_use_id:call.id??raw.tool_use_id,tool_name:call.name??raw.tool_name,tool_input:call.args??raw.tool_input,
  tool_response:failed?{result:raw.result,error:raw.error}:raw.result??raw.tool_response});
}

export function antigravityUserId(raw:Record<string,unknown>) {
 const message=object(raw.message),payload=object(raw.payload);
 const id=textField(raw,'uuid','id','message_id','messageId') ?? textField(message,'id') ?? textField(payload,'id');
 return textField(raw,'turn_id','prompt_id','generation_id','turnId') ?? textField(payload,'turn_id')
   ?? (id ? `antigravity:user:${id}` : undefined);
}

export function antigravityOutput(name:string,context:string) {
  if(name==='SessionStart')return {injectSteps:[{systemMessage:{systemMessage:context}}]};
  if(name==='PreInvocation')return {injectSteps:[{ephemeralMessage:context}]};
  return '';
}

export async function antigravityIdentity(identity:CreateIdentity,name:string,raw:Record<string,unknown>,env:NodeJS.ProcessEnv):Promise<CreateIdentity> {
 if(name!=='PreInvocation')return identity;
 if(identity.nativeTurnId)return {...identity,event:'turn-start'};
 const path=textField(raw,'transcript_path','transcriptPath');
 const user=path?await readUserIdentity(path.startsWith('~/')?join(env.HOME??homedir(),path.slice(2)):path,
   identity.nativeSessionId,identity.agentType).catch(()=>undefined):undefined;
 return user?{...identity,event:'turn-start',nativeTurnId:user.nativeTurnId}:{...identity,event:'turn-end'};
}
