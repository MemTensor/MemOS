import { dcodeCurrentPrompt } from '../deepagents-dcode/hooks.ts';
import { readSubmission } from './user-identity.ts';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { codeBuddyReplay } from '../codebuddy-cli/hooks.ts';
import { hookAdapters, hookTranscriptPath } from '../hook-adapters.ts';
import type { AgentEvent, TraceInput } from '../types.ts';
import { awaitingNative, boundaryMirror, nativeBoundary, nativeConversation, recoveredTurn } from './hook-messages.ts';
import { isAnswer } from './message-content.ts';
import { normalizeTaskTrace, isInternalTranscriptRecord } from './task-trace.ts';
import { object, readTranscript, textField } from './transcript.ts';

// Decode the host file without running lifecycle, retrieval or callback synthesis.
export async function decodeHookTranscript(event:AgentEvent,name:string,env:NodeJS.ProcessEnv,interactive=false,submission?:TraceInput) {
 const {agentType,nativeSessionId}=event,raw=object(event.raw);
 const transcriptPath=hookTranscriptPath(event,raw,name);
 // Grok has explicit retrieval only. Its next prompt also closes a missing Stop.
 const fastSubmit=interactive && agentType!=='grok-build' && event.event==='turn-start' && (submission || textField(raw,'submitted_prompt','prompt'));
 let records:TraceInput[]=submission ? [submission] : [];
 if (transcriptPath && !fastSubmit) {
   const path=transcriptPath.startsWith('~/')?join(env.HOME ?? homedir(),transcriptPath.slice(2)):transcriptPath;
   try {
     if(interactive && agentType==='antigravity-cli' && name==='PreInvocation'){
       const current=await readSubmission(path,nativeSessionId,agentType);
       if(current)records.push(current);
     } else records=await readTranscript(path,`${agentType}:${nativeSessionId}`);
   } catch(error) { if (object(error).code!=='ENOENT') throw error; }
 }
 event.records=records;
 const submitted=event.event==='turn-start';
 const handled=hookAdapters[agentType]?.(event,name,env);
 if(agentType==='qwenwork-cn'||agentType==='workbuddy')return {records,handled};
 const native=nativeConversation(event);
 const prompt=event.event==='turn-start',stop=event.event==='turn-end';
 const latest=(prompt||stop)&&!handled ? records.findLast(r=>r.message&&(r.message.role==='user'||isAnswer(r.message))
   &&!isInternalTranscriptRecord(agentType,object(r.raw))) : undefined;
 const mirror=prompt&&boundaryMirror(event,latest,textField(raw,'submitted_prompt','prompt'));
 const current=prompt&&(!submitted||mirror||native&&agentType==='deepagents-dcode'&&dcodeCurrentPrompt(latest));
 attributeTranscriptTurns(records,event,current);
 if(native&&stop&&!event.nativeTurnId)event.turnKey=nativeBoundary(event);
 return {records,handled:handled||mirror||native&&(prompt||stop)||
   stop&&boundaryMirror(event,latest,textField(raw,'last_assistant_message','lastAssistantMessage'))};
}

/** Provisional groups. Persisted native record ownership takes priority at capture. */
export function attributeTranscriptTurns(records:TraceInput[],event:AgentEvent,latestIsPrompt=false):void {
 const starts:number[]=[];
 let kept=0;
 for(const record of records){
  if(isInternalTranscriptRecord(event.agentType,object(record.raw)))continue;
  if(normalizeTaskTrace(event.agentType,record)?.message?.role==='user')starts.push(kept);
  records[kept++]=record;
 }
 records.length=kept;
 let key:string|undefined;
 let next=0;
 for(let index=0;index<records.length;index++){
  const record=records[index]!;
  if(index===starts[next]){
   const historical=++next<starts.length || (event.event==='turn-start'&&!latestIsPrompt);
   key=record.nativeTurnId;
   key??=historical?`transcript:${record.sourceId}`:event.nativeTurnId ?? (latestIsPrompt?event.turnKey:undefined);
  } else if(record.nativeTurnId) key=record.nativeTurnId;
  if(!record.nativeTurnId&&key)record.nativeTurnId=key;
 }
}

// The inbox carries the original attribution, not a second interactive Hook.
export async function refreshNativeTurn(event:AgentEvent,home?:string) {
 const refreshed={...event};
 await decodeHookTranscript(refreshed,event.event==='turn-start'?'UserPromptSubmit':'Stop',{HOME:home});
 const key=nativeBoundary(refreshed);
 if(!key)return false;
 const records=recoveredTurn(event,refreshed.records??[],key);
 if(!records)return false;
 if(event.agentType==='codebuddy-cli')refreshed.raw=codeBuddyReplay(event,key);
 refreshed.records=records;
 if(awaitingNative(refreshed))return false;
 event.records=records;
 event.raw=refreshed.raw;
 if(!event.nativeTurnId)event.turnKey=key;
 return true;
}

/** Transcript-backed hooks notify the durable reader; only transcript records become task messages. */
export function transcriptNotification(event: AgentEvent, name: string, env: NodeJS.ProcessEnv): AgentEvent {
  const raw = object(event.raw);
  const expand = (path: string | undefined) => path?.startsWith('~/') ? join(env.HOME ?? homedir(), path.slice(2)) : path;
  return { ...event, records: [], raw: { ...raw, hook_event_name: name,
    transcript_path: expand(textField(raw, 'transcript_path', 'transcriptPath')),
    agent_transcript_path: expand(textField(raw, 'agent_transcript_path')),
  } };
}
