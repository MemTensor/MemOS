import { randomUUID } from 'node:crypto';
import { messageMetadata } from '../../_shared/transcript.ts';
import { isMemoryActive, serviceRequest } from '../../_shared/client.ts';
import { createIdentity, requestCreateContext, type CreateCallContext, type CreateContextRequest } from '../../_shared/create-context.ts';
import type { AgentEvent, EventResult, Message, TraceInput } from '../../types.ts';
import { contextWorkMs, currentBudget, throwIfExpired, withDeadline } from '../../_shared/deadline.ts';
export type Send = ((event: AgentEvent) => Promise<EventResult>) & { activation?: typeof isMemoryActive; createContext?: CreateContextRequest; delivered?: (sessionId:string,identity:Pick<AgentEvent,'agentType'|'nativeSessionId'>)=>Promise<void> };
export const sendEvent: Send = Object.assign((event:AgentEvent) => serviceRequest<EventResult>('/api/events', event), {activation:isMemoryActive,createContext:requestCreateContext,
 delivered:async(sessionId:string,identity:Pick<AgentEvent,'agentType'|'nativeSessionId'>)=>{await serviceRequest('/api/context-delivery',sessionId?{sessionId}:identity);}});
export type Data = Record<string, any>;
export function message(raw: Data): Message | undefined {
 const role = raw.role === 'toolResult' ? 'tool' : raw.role;
 if (typeof role !== 'string') return undefined;
 return { ...raw, role, content: raw.content ?? raw.parts ?? raw.text ?? '' };
}
/** Shared local transport only. Host entry points own identity and event semantics. */
export class Bridge {
 readonly turns = new Map<string, string>();
 readonly contexts = new Map<string, EventResult>();
 readonly creationContexts = new Map<string, CreateCallContext>();
 private readonly retrievals = new Map<string, { conversationId: string; content: string; delivered: boolean }>();
 private readonly overviews = new Map<string,{content:string;sessionId:string;delivered:boolean;acknowledged:boolean}>();
 private readonly pending = new Map<string, Promise<EventResult>>();
 readonly agent: string; readonly cwd: string; readonly send: Send;
 constructor(agent: string, cwd: string, send: Send = sendEvent) { this.agent=agent;this.cwd=cwd;this.send=send; }
 async active(session: string) {
  try {
   // Injected transports own their activation probe; the production transport always supplies it.
   if (!this.send.activation || await this.send.activation(this.agent,this.cwd,session)) return true;
  } catch (error) { this.clear(session); throw error; }
  this.clear(session); return false;
 }
 private clear(session: string) { this.contexts.delete(session);this.retrievals.delete(session);this.overviews.delete(session);if(!this.send.createContext)this.turns.delete(session); }
 async start(session: string) { return this.dispatch(session,'session-start'); }
 async prepareCreation(session:string,event:AgentEvent['event'],turnKey?:string,createdAt?:string) {
  if(!this.send.createContext)return;
  throwIfExpired(currentBudget().deadlineAt);
  this.creationContexts.delete(session);
  const creation=await this.send.createContext(createIdentity({agentType:this.agent,nativeSessionId:session,cwd:this.cwd,event,turnKey,createdAt:createdAt ?? new Date().toISOString()}));
  throwIfExpired(currentBudget().deadlineAt);
  if(creation.createContext)this.creationContexts.set(session,creation);
 }
 async turn(session: string, key: string, records: TraceInput[] = [], userInput?: string) {
  if (!session || !key) throw new Error('Host session and user input identity are required');
  return this.dispatch(session,'turn-start',records, key,userInput);
 }
 async trace(session: string, raw: unknown, sourceId: string = randomUUID(), normalized?: Message, nativeTurnId = this.turns.get(session)) {
  return this.dispatch(session,'trace-available',[{sourceId,raw,message:normalized,nativeTurnId}],nativeTurnId);
 }
 async dispatch(session: string, event: AgentEvent['event'], records?: TraceInput[], turnKey = this.turns.get(session), userInput?: string) {
  if (!session) throw new Error('Host session identity is required');
  const deadlineAt=currentBudget().deadlineAt??Date.now()+contextWorkMs;
  const input:AgentEvent={agentType:this.agent,nativeSessionId:session,cwd:this.cwd,event,turnKey,records,deadlineAt,...(userInput !== undefined ? {userInput} : {})};
  // Hosts may fire observers without awaiting them; completion must follow prior captures.
  const previous=this.pending.get(session);
  const dispatch=async():Promise<EventResult>=>{
   throwIfExpired(deadlineAt);
   if(event==='turn-start'&&turnKey) {
    if(this.turns.get(session)!==turnKey){this.retrievals.delete(session);this.contexts.delete(session);}
    this.turns.set(session,turnKey);
   }
   if(this.send.createContext&&event!=='trace-available') {
    const startedAt = records?.map(record => messageMetadata(record.message ?? {role:'user',content:''},record.raw).chat_time).filter((time):time is string=>!!time).sort()[0];
    await this.prepareCreation(session,event,turnKey,startedAt);
   }
   if (!await this.active(session)) return {sessionId:'',conversationId:null,context:'',overview:''};
   throwIfExpired(deadlineAt);
   const result=await this.send(input);
   throwIfExpired(deadlineAt);
   const overview=this.overviews.get(session);
   if(event==='session-start') {
    this.overviews.set(session,{content:result.overview,sessionId:result.sessionId,
     delivered:!!result.overviewDelivered,acknowledged:!!result.overviewDelivered});
   } else if(overview&&overview.content!==result.overview) {
    this.overviews.set(session,{...overview,content:result.overview,sessionId:result.sessionId});
   } else if(overview)overview.sessionId=result.sessionId;
   const previous=this.retrievals.get(session);
   if (result.retrieval && result.conversationId) this.retrievals.set(session,{conversationId:result.conversationId,
    content:result.retrieval.content,delivered:previous?.conversationId===result.conversationId&&previous.delivered});
   else if(previous?.conversationId!==result.conversationId)this.retrievals.delete(session);
   if (result.sessionId) this.contexts.set(session,result);
   else {this.contexts.delete(session);this.retrievals.delete(session);}
   return result;
  };
  const result=withDeadline(deadlineAt,()=>previous ? previous.catch(()=>{}).then(dispatch) : dispatch());
  this.pending.set(session,result);
  return result;
 }
 overview(session:string) { return this.overviews.get(session)?.content??''; }
 pendingOverview(session:string) {const overview=this.overviews.get(session);return overview&&!overview.delivered?overview.content:'';}
 historyContext(session:string) { const retrieval=this.retrievals.get(session);return [this.pendingOverview(session),retrieval&&!retrieval.delivered?retrieval.content:''].filter(Boolean).join('\n\n'); }
 async delivered(session:string) {
  if(!await this.active(session))return;
  const overview=this.overviews.get(session);
  if(overview?.content&&!overview.acknowledged){
   try{await this.send.delivered?.(overview.sessionId,{agentType:this.agent,nativeSessionId:session});overview.acknowledged=true;}
   catch{/* Keep confirmation retryable without dropping or repeating the host context. */}
   finally{overview.delivered=true;}
  }
  const retrieval=this.retrievals.get(session);if(retrieval)retrieval.delivered=true;
 }
 context(session:string) { return this.retrievals.get(session)?.content ?? ''; }
}
