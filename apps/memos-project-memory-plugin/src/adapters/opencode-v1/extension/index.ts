import { withMemoryGuidance } from '../../_shared/memory-guidance.ts';
import { sourceRow } from '../../_shared/transcript.ts';
import type { Data, Send } from './bridge.ts';
import { captureBridge, captureRecords } from './capture.ts';
import { userInputText } from '../../_shared/user-input.ts';
import { routingEnvironmentKeys } from '../../_shared/native-memos-tool.ts';
interface Input { directory:string; client?: { session:{messages(input:Data):Promise<{data?:Data[]}>} } }
interface ToolContext {sessionID:string;key:string;context:string}
export async function createHooks(input: Input, send?: Send, agent='opencode-v1') {
 const {bridge,parents}=captureBridge(agent,input.directory,send);
 const contexts=new Map<string,{key:string;context:string}>(),calls=new Map<string,Readonly<ToolContext>>();
 const callKey=(session:string,call:string)=>JSON.stringify([session,call]);
 async function replay(sessionID:string,key=bridge.turns.get(sessionID)) {
  if(!key||!await bridge.active(sessionID))return;
  const result=await input.client?.session.messages({path:{id:sessionID}});
  for(const record of result?.data??[]) {
   const info=record.info;
   if(!info || (info.role==='user' ? info.id!==key : info.parentID!==key))continue;
   for(const row of captureRecords(sourceRow(info),record.parts??[],key))await bridge.trace(sessionID,row.raw,row.sourceId,row.message,key);
  }
 }
 return {
  async 'tool.execute.before'(event:{sessionID:string;callID:string;tool:string},_output:{args:unknown}) {
   const id=callKey(event.sessionID,event.callID);calls.delete(id);
   const result=await input.client?.session.messages({path:{id:event.sessionID}});
   const records=result?.data??[];
   const assistant=records.find(record=>record.info?.role==='assistant'
    &&record.parts?.some((part:Data)=>part.type==='tool'&&part.callID===event.callID));
   const key=assistant?.info.parentID;
   if(typeof key!=='string'||!records.some(record=>record.info?.role==='user'&&record.info.id===key))return;
   const prepared=contexts.get(event.sessionID);
   if(prepared?.key===key&&prepared.context)calls.set(id,Object.freeze({sessionID:event.sessionID,key,context:prepared.context}));
  },
  // 1.19.6 supplies callID for native shell tools. PTYs and older hosts without
  // it receive no route; the latest session token cannot identify their turn.
  async 'shell.env'(event:{sessionID?:string;callID?:string;cwd:string},output:{env:Record<string,string|undefined>}) {
   for(const key of routingEnvironmentKeys)output.env[key]=undefined;
   output.env.MEMOS_PM_BIND_CONTEXT='';
   if(!event.sessionID||!event.callID)return;
   const snapshot=calls.get(callKey(event.sessionID,event.callID));
   if(snapshot)output.env.MEMOS_PM_BIND_CONTEXT=snapshot.context;
  },
  async 'chat.message'(event:{sessionID:string;messageID?:string},output:{message:Data;parts:Data[]}) {
   const id=output.message.id??event.messageID;
   if(typeof id!=='string') throw new Error('OpenCode user message ID missing');
   const records=captureRecords({...sourceRow(output.message),id},output.parts,id);
   contexts.delete(event.sessionID);
   await bridge.turn(event.sessionID,id,records,userInputText(records[0]?.message?.content??''));
   const context=bridge.creationContexts.get(event.sessionID)?.createContext;
   if(context&&bridge.turns.get(event.sessionID)===id)contexts.set(event.sessionID,{key:id,context});
  },
  async 'experimental.chat.system.transform'(event:{sessionID?:string},output:{system:string[]}) {
   if(event.sessionID) {
    const active=await bridge.active(event.sessionID);
    if(active)await bridge.dispatch(event.sessionID,'trace-available');
    const context=active?withMemoryGuidance(bridge.overview(event.sessionID),bridge.context(event.sessionID)):'';
    if(context){if(!output.system.includes(context))output.system.push(context);if(active)await bridge.delivered(event.sessionID);}
   }
  },
  async 'tool.execute.after'(event:{sessionID:string;callID:string;tool:string;args:unknown},_output:Data) {
   const id=callKey(event.sessionID,event.callID),snapshot=calls.get(id);
   try {if(snapshot)await replay(event.sessionID,snapshot.key);}
   finally {calls.delete(id);}
  },
  async event({event}:{event:Data}) {
   const p=event.properties??{};const sid=p.sessionID??p.info?.sessionID??p.part?.sessionID??(event.type?.startsWith('session.')?p.info?.id:undefined);
   if(!sid)return;
   if((event.type==='session.created'||event.type==='session.updated')&&typeof p.info?.parentID==='string')parents.set(sid,p.info.parentID);
   const key=bridge.turns.get(sid);
   if(event.type==='session.created')await bridge.start(sid);
   if(event.type==='session.idle'||(event.type==='session.status'&&p.status?.type==='idle')){await replay(sid,key);if(key)await bridge.dispatch(sid,'turn-end',undefined,key);}
   if(event.type==='session.deleted'){
    await bridge.dispatch(sid,'session-end');parents.delete(sid);contexts.delete(sid);
    for(const [id,call] of calls)if(call.sessionID===sid)calls.delete(id);
   }
  },
 };
}
export default async function plugin(input:Input) { return createHooks(input); }
