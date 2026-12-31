import { codeBuddyGeneration, waitingForCodeBuddyAnswer } from '../codebuddy-cli/hooks.ts';
import { dcodePromptId, recoverDcodeTurn } from '../deepagents-dcode/hooks.ts';
import { droidAnswerTurn, droidMessageId } from '../factory-droid/hooks.ts';
import { grokUserText } from '../grok-build/transcript.ts';
import { qwenPromptId } from '../qwen-code/hooks.ts';
import { hasTaskContent, isAnswer } from './message-content.ts';
import type { AgentEvent, Message, TraceInput } from '../types.ts';
import { object, textField } from './transcript.ts';

// Only opt in for a protocol which promises a native conversation log.
// Older hook-only versions and one-message exports retain their callbacks.
export function nativeConversation(event: AgentEvent) {
 const raw=object(event.raw);
 if(!textField(raw,'transcript_path','transcriptPath')||event.parentNativeSessionId)return false;
 switch(event.agentType){
  case 'qwen-code': return !!qwenPromptId(raw);
  case 'codebuddy-cli': return !!codeBuddyGeneration(raw);
  case 'factory-droid': return !!droidMessageId(raw);
  case 'deepagents-dcode': return !!dcodePromptId(raw);
  default: return false;
 }
}

export function nativeBoundary(event: AgentEvent) {
 if(event.agentType==='factory-droid'&&event.event==='turn-end')return droidAnswerTurn(event);
 return event.nativeTurnId??event.turnKey;
}

export function hookOutcome(event:AgentEvent):'cancelled'|'failed'|'interrupted'|undefined {
 const raw=object(event.raw);
 switch(String(raw.status??raw.stop_reason??raw.reason).toLowerCase()){
  case 'cancelled': case 'canceled': case 'aborted': return 'cancelled';
  case 'failed': case 'error': return 'failed';
  case 'interrupted': return 'interrupted';
 }
}

// A Stop is a request to close one native turn. Capture, acknowledgment and
// recovery use the same evidence, even when there is already assistant prose.
export function awaitingNative(event: AgentEvent) {
 if(!nativeConversation(event)||!['turn-start','turn-end'].includes(event.event))return false;
 if(event.event==='turn-end'&&hookOutcome(event))return false;
 const key=nativeBoundary(event);
 if(!key)return true;
 const current=event.records?.filter(r=>r.nativeTurnId===key&&r.message&&hasTaskContent(r.message))??[];
 if(!current.some(r=>r.message?.role==='user'))return true;
 if(event.event==='turn-start')return false;
 const last=current.at(-1);
 if(!last?.message||!isAnswer(last.message))return true;
 return event.agentType==='codebuddy-cli' && waitingForCodeBuddyAnswer(event,last,mirrorText(event.agentType,last.message));
}

export function recoveredTurn(event:AgentEvent, records:TraceInput[], key:string) {
 return event.agentType==='deepagents-dcode' ? recoverDcodeTurn(event,records,key) : records.filter(r=>r.nativeTurnId===key);
}

// Mixed protocols may provide a callback-only message. Require a single native
// text envelope and an exact match within the proven turn. Never match two
// native rows, tool results, attachments or unrelated display events.
export function mirrorText(agent: string, message: Message) {
 if(message.tool_calls?.length||message.tool_call_id||message.role==='assistant'&&!isAnswer(message))return;
 let content=message.content;
 if(Array.isArray(content)){
  if(content.length!==1)return;
  const block=object(content[0]);
  if(!['input_text','text','output_text'].includes(String(block.type))||typeof block.text!=='string')return;
  content=block.text;
 }
 if(typeof content!=='string'||!content)return;
 if(agent==='grok-build'&&message.role==='user')return grokUserText(content);
 return content;
}

// Both live decoding and a later file reread must use the same identity rules.
// A row UUID can survive in the envelope even when it is absent from message.id.
export function sameBoundary(agent:string, native:TraceInput, hook:Pick<TraceInput,'raw'|'nativeTurnId'|'message'>) {
 const message=native.message, callback=hook.message;
 if(!message||!callback||message.role!==callback.role||!callback.content)return false;
 const turn=hook.nativeTurnId;
 if(native.nativeTurnId&&turn&&native.nativeTurnId!==turn)return false;
 const id=textField(object(hook.raw),'message_id','messageId')??callback.id;
 const nativeId=message.id??textField(object(native.raw),'uuid','id','message_id','messageId');
 if(id&&nativeId ? id!==nativeId : !turn||native.nativeTurnId!==turn)return false;
 return mirrorText(agent,message)===callback.content;
}

export function boundaryMirror(event:AgentEvent, row:TraceInput|undefined, body:string|undefined) {
 return !!row&&!!body&&sameBoundary(event.agentType,row,{
  raw:event.raw,nativeTurnId:event.nativeTurnId,
  message:{role:event.event==='turn-start'?'user':'assistant',content:body},
 });
}
