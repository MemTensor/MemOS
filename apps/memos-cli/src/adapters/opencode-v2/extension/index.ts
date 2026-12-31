import { withMemoryGuidance } from '../../_shared/memory-guidance.ts';
import { captureEvent } from '../../_shared/transcript.ts';
import type { Data, Send } from '../../_shared/native-bridge.ts';
import { captureBridge } from '../../opencode/bridge.ts';
import { captureRecords } from './capture.ts';
import { createNativeMcp, nativeMcpTools, type NativeMcp } from '../../_shared/native-mcp.ts';
import { userInputText } from '../../_shared/user-input.ts';
interface Registration {dispose():Promise<void>}
interface Context {
 app?:{version?:string};
 location:{directory:string};
 session:{hook(name:string,callback:(input:Data)=>Promise<void>|void):Promise<Registration>};
 tool?:{hook(name:string,callback:(input:Data)=>Promise<void>|void):Promise<Registration>;transform(callback:(editor:{add(tool:Data):void;remove(id:string):void})=>void):Promise<Registration>};
 event:{subscribe(options:{signal:AbortSignal}):AsyncIterable<Data>};
}
/** OpenCode v2 accepts a plain plugin object without a runtime SDK import. */
export function createPlugin(send?:Send,mcp:NativeMcp=createNativeMcp('opencode-v2')){return {id:'memos-project-memory',async setup(ctx:Context){
 const version=ctx.app?.version;
 if(version&&version!=='unknown'&&!/^v?2\./.test(version))throw new Error('OpenCode v2 integration loaded by another major version');
 const {bridge,parents}=captureBridge('opencode-v2',ctx.location.directory,send);const controller=new AbortController();
 const admitted=new Map<string,string>();
 const owners=new Map<string,string>(),calls=new Map<string,{messageID:string;context:string}>();
 const scoped=(session:string,id:string)=>JSON.stringify([session,id]);
 const registrations:Registration[]=[];
 const messages=new Map<string,Map<string,{info:Data;parts:string|Data[];key:string}>>();
 const prompts=new Map<string,Data>();
 const prompt=await ctx.session.hook('prompt',async input=>{
  const records=captureRecords(captureEvent({...input,id:input.messageID,role:'user'}),typeof input.prompt==='string'||Array.isArray(input.prompt)?input.prompt:input.prompt?.text??'',input.messageID);
  await bridge.turn(input.sessionID,input.messageID,records,userInputText(records[0]?.message?.content??''));
  owners.set(scoped(input.sessionID,input.messageID),input.messageID);
  if(records[0]?.message&&!records[0].message.chat_time)prompts.set(scoped(input.sessionID,input.messageID),records[0].message);
 });
 const context=await ctx.session.hook('context',async input=>{
  const active=await bridge.active(input.sessionID);
  if(active)await bridge.dispatch(input.sessionID,'trace-available');
  // Keep routing tokens out of model input. Resolve each tool call against its own turn.
  const text=active?withMemoryGuidance(bridge.overview(input.sessionID),bridge.context(input.sessionID)):'';if(text){if(!input.system.some((part:Data)=>part.type==='text'&&part.text===text))input.system.push({type:'text',text});if(active)await bridge.delivered(input.sessionID);}
 });
 if(ctx.tool){
  registrations.push(await ctx.tool.hook('execute.before',input=>{
   const key=owners.get(scoped(input.sessionID,input.messageID));
   const id=scoped(input.sessionID,input.id);calls.delete(id);
   const context=bridge.currentCreation(input.sessionID,key)?.mcpContext;
   if(context)calls.set(id,Object.freeze({messageID:input.messageID,context}));
  }));
  registrations.push(await ctx.tool.hook('execute.after',input=>{calls.delete(scoped(input.sessionID,input.id));}));
  registrations.push(await ctx.tool.transform(editor=>{
   for(const definition of nativeMcpTools)editor.add({name:definition.nativeName,description:definition.description,input:definition.inputSchema,options:{codemode:false},
    async execute(args:unknown,execution:Data){
     const snapshot=calls.get(scoped(execution.sessionID,execution.id));
     const owner=owners.get(scoped(execution.sessionID,execution.messageID));
     // Codemode can invoke a registered tool without a second execute.before.
     // Its native message must still prove the exact admitted user; never use session latest alone.
     const current=bridge.currentCreation(execution.sessionID,owner)?.mcpContext;
     const context=snapshot&&(snapshot.messageID!==execution.messageID||current!==snapshot.context)?'':current;
     if(!context)throw new Error('This execution lacks valid host context');
     const result=await mcp.call(definition.name,args,context,execution.signal);
     return {content:JSON.stringify(result.structuredContent??{content:result.content,isError:result.isError??false})};
    },
   });
  }));
 }
 const stream=(async()=>{for await(const event of ctx.event.subscribe({signal:controller.signal})){
  const data=event.data??{};const sid=data.sessionID??data.session?.id??(event.durable?.aggregateID?.startsWith('ses_')?event.durable.aggregateID:undefined);
  if(!sid)continue;
  if(typeof data.session?.parentID==='string')parents.set(sid,data.session.parentID);
  if(event.type==='session.created') {
   if(typeof data.parentID==='string')parents.set(sid,data.parentID);
   await bridge.start(sid);
  }
  if(event.type==='session.execution.started')admitted.delete(sid);
  if(event.type==='session.inbox.delivered'){
   // Delivery, not prompt recency, establishes which accepted user owns this execution.
   const key=owners.get(scoped(sid,data.inboxID));if(key)admitted.set(sid,key);else admitted.delete(sid);
   const id=scoped(sid,data.inboxID),user=prompts.get(id);prompts.delete(id);
   if(user&&event.created&&admitted.get(sid)===data.inboxID){
    const records=captureRecords(captureEvent({id:data.inboxID,role:'user',timestamp:event.created}),user.content,data.inboxID);
    await bridge.dispatch(sid,'trace-available',records,data.inboxID);
   }
  }
  if(['session.step.started','session.next.step.started'].includes(event.type)){
   const key=admitted.get(sid),id=data.assistantMessageID;
   if(key&&typeof id==='string'){
    owners.set(scoped(sid,id),key);
    const pending=messages.get(sid)??new Map();
    if(!pending.has(id))pending.set(id,{info:captureEvent({id,role:'assistant',timestamp:data.started}),parts:[],key});
    messages.set(sid,pending);
   }
  }
  const key=admitted.get(sid)??bridge.turns.get(sid);
  // OpenCode 2.3 persists delivery.created, step.started and tool ran/completed separately.
  const step=messages.get(sid)?.get(data.assistantMessageID);
  if(step&&Array.isArray(step.parts)){
   const parts=step.parts;
   if(event.type==='session.text.ended'&&typeof data.text==='string'){
    const index=parts.findIndex(p=>p.type==='text'&&p.ordinal===data.ordinal);
    parts[index<0?parts.length:index]={type:'text',ordinal:data.ordinal,text:data.text};
   }
   if(event.type==='session.tool.input.started'&&data.id&&data.name&&!parts.some(p=>p.id===data.id))
    parts.push({type:'tool',id:data.id,name:data.name,state:{status:'pending'},time:{}});
   const tool=parts.find(p=>p.type==='tool'&&p.id===data.id);
   if(tool&&event.type==='session.tool.called'){
    tool.state={status:'running',input:data.input};tool.time.ran=event.created;
   }
   if(tool&&tool.state.status!=='pending'&&['session.tool.success','session.tool.error','session.tool.failed'].includes(event.type)){
    tool.state={...tool.state,status:event.type==='session.tool.success'?'completed':'error',content:data.content,error:data.error};
    tool.time.completed=event.created;
   }
  }
  const native=data.message??data.info;
  if(native){
   const info={...native,role:native.role??native.type};const id=info.id??event.id;
   if(typeof id==='string'&&info.role==='assistant'&&typeof info.parentID==='string'){
    const parent=owners.get(scoped(sid,info.parentID));if(parent)owners.set(scoped(sid,id),parent);
   }
   const owner=owners.get(scoped(sid,id));
   if(owner&&key===owner){
    const pending=messages.get(sid)??new Map(),previous=pending.get(id);
    pending.set(id,{info:captureEvent({...info,id,timestamp:info.timestamp??info.createdAt??event.timestamp}),
     parts:info.content??info.parts??(typeof info.text==='string'?info.text:previous?.parts??[]),key:owner});messages.set(sid,pending);
   }
  }
  const part=data.part;
  if(part&&typeof part.messageID==='string'){
   const pending=messages.get(sid),snapshot=pending?.get(part.messageID);
   if(snapshot){const parts=Array.isArray(snapshot.parts)?snapshot.parts:[];
    snapshot.parts=[...parts.filter(item=>item.id!==part.id),part];}
  }
  const terminal=['session.execution.succeeded','session.execution.failed','session.execution.interrupted','session.idle'].includes(event.type)
   ||event.type==='session.status'&&data.status?.type==='idle';
  if(terminal){
   admitted.delete(sid);
   for(const id of calls.keys())if(JSON.parse(id)[0]===sid)calls.delete(id);
   for(const snapshot of messages.get(sid)?.values()??[]){
    const records=captureRecords(snapshot.info,snapshot.parts,snapshot.key);
    if(records.length)await bridge.dispatch(sid,'trace-available',records,snapshot.key);
   }
   messages.delete(sid);
   if(key&&!(event.type==='session.execution.interrupted'&&data.reason==='shutdown'))await bridge.dispatch(sid,'turn-end',undefined,key);
  }
  if(event.type==='session.deleted'){await bridge.dispatch(sid,'session-end');messages.delete(sid);parents.delete(sid);for(const id of owners.keys())if(JSON.parse(id)[0]===sid){owners.delete(id);prompts.delete(id);}}
 }})();
 // The async iterator is managed by this plugin's cleanup, never an unowned subscription.
 stream.catch(error=>{if(!controller.signal.aborted)process.stderr.write(`MemOS OpenCode v2 events: ${String(error)}\n`);});
 return async()=>{controller.abort();await Promise.all([prompt.dispose(),context.dispose(),...registrations.map(item=>item.dispose())]);calls.clear();prompts.clear();owners.clear();admitted.clear();await mcp.close();await stream.catch(()=>{});};
 }};}
export default createPlugin();
