import { stageCapture } from './capture-inbox.ts';
import { adapterConfigured } from './installation.ts';
import { retrievalNotice } from './memory-guidance.ts';
import { randomUUID } from 'node:crypto';
import { messageMetadata } from './transcript.ts';
import { isMemoryActive, serviceRequest, withHookAgent } from './client.ts';
import { createIdentity, requestCreateContext, type CreateCallContext, type CreateContextRequest } from './create-context.ts';
import type { AgentEvent, EventResult, Message, TraceInput } from '../types.ts';
import { contextWorkMs, currentBudget, throwIfExpired, withDeadline } from './deadline.ts';
export type Send = ((event: AgentEvent) => Promise<EventResult>) & { stage?: typeof stageCapture; activation?: typeof isMemoryActive; createContext?: CreateContextRequest; delivered?: (sessionId:string,identity:Pick<AgentEvent,'agentType'|'nativeSessionId'>)=>Promise<void> };
// Native extensions can stay loaded across uninstall and reinstall. Check each
// callback, including the activation and context probes that precede capture.
export const sendEvent: Send = Object.assign(async (event: AgentEvent) =>
 await withHookAgent(event.agentType, () => serviceRequest<EventResult>('/api/events', event))
   ?? {sessionId:'', conversationId:null, context:'', overview:''}, {
 stage: stageCapture,
 activation: async (...args: Parameters<typeof isMemoryActive>) =>
   await withHookAgent(args[0], () => isMemoryActive(...args)) ?? false,
 createContext: async (identity: Parameters<CreateContextRequest>[0]) =>
   await withHookAgent(identity.agentType, () => requestCreateContext(identity)) ?? {createContext:''},
 delivered: async (sessionId: string, identity: Pick<AgentEvent,'agentType'|'nativeSessionId'>) => {
   await withHookAgent(identity.agentType, () => serviceRequest('/api/context-delivery', sessionId ? {sessionId} : identity));
 },
});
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
 private readonly deferred = new Map<string, TraceInput[]>();
 private readonly pending = new Map<string, Promise<EventResult>>();
 readonly agent: string; readonly cwd: string; readonly send: Send;
 constructor(agent: string, cwd: string, send: Send = sendEvent) { this.agent=agent;this.cwd=cwd;this.send=send; }
 async active(session: string) {
  try {
   if (this.send.stage && !process.env.MEMOS_PM_URL) {
    if (adapterConfigured(this.agent)) return true;
    this.clear(session);
    return false;
   }
   // Injected transports own their activation probe; the production transport always supplies it.
   if (!this.send.activation || await this.send.activation(this.agent,this.cwd,session)) return true;
  } catch (error) { this.clear(session); throw error; }
  this.clear(session); return false;
 }
 private clear(session: string) { this.contexts.delete(session);this.retrievals.delete(session);this.overviews.delete(session);if(!this.send.createContext)this.turns.delete(session); }
 currentCreation(session:string,key?:string) {
  return key && this.turns.get(session)===key ? this.creationContexts.get(session) : undefined;
 }
 async start(session: string) { return this.dispatch(session,'session-start'); }
 private async prepareCreation(session:string,event:AgentEvent['event'],turnKey?:string,createdAt?:string) {
  if(!this.send.createContext)return;
  throwIfExpired(currentBudget().deadlineAt);
  this.creationContexts.delete(session);
  const creation=await this.send.createContext(createIdentity({agentType:this.agent,nativeSessionId:session,cwd:this.cwd,event,turnKey,createdAt:createdAt ?? new Date().toISOString()}));
  throwIfExpired(currentBudget().deadlineAt);
  if(event==='turn-start'&&creation.createContext)this.creationContexts.set(session,creation);
 }
 async turn(session: string, key: string, records: TraceInput[] = [], userInput?: string) {
  if (!session || !key) throw new Error('Host session and user input identity are required');
  return this.dispatch(session,'turn-start',records, key,userInput);
 }
 async trace(session: string, raw: unknown, sourceId: string = randomUUID(), normalized?: Message, nativeTurnId = this.turns.get(session)) {
  return this.dispatch(session,'trace-available',[{sourceId,raw,message:normalized,nativeTurnId}],nativeTurnId);
 }
 private async sendCapture(input: AgentEvent, staged: boolean): Promise<EventResult> {
  const {nativeSessionId,agentType,cwd,deadlineAt,turnKey,records=[]}=input;
  const pending=this.deferred.get(nativeSessionId) ?? [];
  const batch=pending.length ? [...pending,...records] : records;
  let next=0;
  try {
   try {
    return await this.send(pending.length ? {...input,records:batch} : input);
   } catch(error) {
    // Only an explicit refusal before dispatch can safely be split.
    if((error as NodeJS.ErrnoException)?.code!=='CAPTURE_TOO_LARGE' || (!pending.length && records.length<2))throw error;
   }
   // Keep start/retrieval on the first current record and completion on the last.
   // Older records retain their own turn, even across a failed split.
   const boundary=input.event==='turn-start' ? pending.length : batch.length-1;
   let result: EventResult | undefined;
   let oversized: unknown;
   for(;next<batch.length;next++) {
    throwIfExpired(deadlineAt);
    const record=batch[next]!;
    const original=records.length>0 && next===boundary;
    try {
     const response=await this.send(original ? {...input,records:[record]} : {
      agentType,nativeSessionId,cwd,deadlineAt,event:'trace-available',
      turnKey:record.nativeTurnId ?? turnKey,records:[record]});
     if(!response.captured)throw new Error('CAPTURE_UNAVAILABLE');
     if(original)result=response;
    } catch(error) {
     if((error as NodeJS.ErrnoException)?.code!=='CAPTURE_TOO_LARGE')throw error;
     if(next>=pending.length)oversized=error;
     else process.stderr.write('[memos-project-memory] CAPTURE_TOO_LARGE\n');
    }
   }
   if(oversized)throw oversized;
   if(result)return result;
   throwIfExpired(deadlineAt);
   return await this.send(input);
  } catch(error) {
   // A local receipt covers only the current callback. Keep the unconfirmed
   // suffix of earlier traces even when this callback was staged successfully.
   if(this.send.createContext) {
    const code=(error as NodeJS.ErrnoException)?.code;
    const retryCurrent=turnKey && !staged && code!=='CAPTURE_TOO_LARGE' && code!=='PAYLOAD_TOO_LARGE';
    const until=retryCurrent ? batch.length : pending.length;
    const unique=new Map<string,TraceInput>();
    if(input.event!=='session-end') {
     for(const record of batch.slice(next,until)) {
      const nativeTurnId=record.nativeTurnId ?? turnKey;
      unique.set(JSON.stringify([nativeTurnId,record.sourceId]),{...record,nativeTurnId});
     }
    }
    if(unique.size)this.deferred.set(nativeSessionId,[...unique.values()]);
    else this.deferred.delete(nativeSessionId);
   }
   throw error;
  }
 }
 async dispatch(session: string, event: AgentEvent['event'], records?: TraceInput[], turnKey = this.turns.get(session), userInput?: string, status?: 'aborted') {
  if (!session) throw new Error('Host session identity is required');
  const deadlineAt=currentBudget().deadlineAt??Date.now()+contextWorkMs;
  const input:AgentEvent={agentType:this.agent,nativeSessionId:session,cwd:this.cwd,event,turnKey,records,deadlineAt,...(status && {raw:{status}}),...(userInput !== undefined ? {userInput} : {})};
  // Hosts may fire observers without awaiting them; completion must follow prior captures.
  const staged=this.send.stage?.(input);
  const previous=this.pending.get(session);
  const dispatch=async():Promise<EventResult>=>{
   throwIfExpired(deadlineAt);
   if(event==='turn-start'&&turnKey) {
    if(this.turns.get(session)!==turnKey){this.retrievals.delete(session);this.contexts.delete(session);}
    this.turns.set(session,turnKey);
   }
   const acknowledge=await staged;
   if(this.send.createContext&&event!=='trace-available') {
    const startedAt = records?.map(record => messageMetadata(record.message ?? {role:'user',content:''},record.raw).chat_time).filter((time):time is string=>!!time).sort()[0];
    try { await this.prepareCreation(session,event,turnKey,startedAt); }
    catch { throwIfExpired(deadlineAt); process.stderr.write('[memos-project-memory] CONTEXT_UNAVAILABLE\n'); }
   }
   const empty = {sessionId:'',conversationId:null,context:'',overview:''};
   let result: EventResult;
   try {
    if (!await this.active(session)) { this.clear(session); this.deferred.delete(session); return empty; }
    throwIfExpired(deadlineAt);
    result=await this.sendCapture(input,!!acknowledge);
    if(result.captured) {
     this.deferred.delete(session);
     await acknowledge?.();
    }
   } catch(error) {
    this.clear(session);
    throwIfExpired(deadlineAt);
    if(!this.send.createContext)throw error;
    const code=(error as {code?:string})?.code;
    const oversized=code==='CAPTURE_TOO_LARGE'||code==='PAYLOAD_TOO_LARGE';
    process.stderr.write('[memos-project-memory] '+(oversized?'CAPTURE_TOO_LARGE':'CAPTURE_UNAVAILABLE')+'\n');
    return {...empty,retrieval:{status:'UNAVAILABLE',content:''}};
   }
   throwIfExpired(deadlineAt);
   if(result.recallAllowed===false) {
    this.clear(session);
    return result;
   }
   // A trace response can refer to the previous stored turn when turn-start failed.
   if(event==='trace-available'&&turnKey&&!this.contexts.has(session))return result;
   const overview=this.overviews.get(session);
   if(event==='session-start') {
    this.overviews.set(session,{content:result.overview,sessionId:result.sessionId,
     delivered:!!result.overviewDelivered,acknowledged:!!result.overviewDelivered});
   } else if(overview&&overview.content!==result.overview) {
    this.overviews.set(session,{...overview,content:result.overview,sessionId:result.sessionId});
   } else if(overview)overview.sessionId=result.sessionId;
   const previous=this.retrievals.get(session);
   if (result.retrieval && result.conversationId) this.retrievals.set(session,{conversationId:result.conversationId,
    content:retrievalNotice(result.retrieval.status)||result.retrieval.content,delivered:previous?.conversationId===result.conversationId&&previous.delivered});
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
