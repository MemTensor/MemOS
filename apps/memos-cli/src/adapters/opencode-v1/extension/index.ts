import { withMemoryGuidance } from '../../_shared/memory-guidance.ts';
import { sourceRow } from '../../_shared/transcript.ts';
import type { Data, Send } from './bridge.ts';
import { captureBridge, captureRecords, internalUser, openCodeTurnOwner } from './capture.ts';
import { userInputText } from '../../_shared/user-input.ts';
import { createNativeMcp, nativeMcpTools, openCodeArgs, type NativeMcp } from '../../_shared/native-mcp.ts';
import { routingEnvironmentKeys } from '../../_shared/native-memos-tool.ts';
interface Input { directory:string; client?: { global?:{health?():Promise<{data?:{version?:string}}>}; session:{messages(input:Data):Promise<{data?:Data[]}>} } }
interface ToolContext {sessionID:string;key:string;context:string;tool:string;messageID:string}
export async function createHooks(input: Input, send?: Send, agent='opencode-v1',options:{mcp?:NativeMcp;schema?:any}={}) {
 if(agent==='opencode-v1'&&input.client?.global?.health){
  const version=(await input.client.global.health()).data?.version;
  if(version&&version!=='unknown'&&!/^v?1\./.test(version))throw new Error('OpenCode v1 integration loaded by another major version');
 }
 const mcp=options.mcp??createNativeMcp(agent);
 const {bridge,parents}=captureBridge(agent,input.directory,send);
 const calls=new Map<string,Readonly<ToolContext>>();
 const callKey=(session:string,call:string)=>JSON.stringify([session,call]);
 async function replay(sessionID:string,key=bridge.turns.get(sessionID),messageID?:string) {
  if(!key||!await bridge.active(sessionID))return;
  const result=await input.client?.session.messages({path:{id:sessionID}});
  const owner=openCodeTurnOwner(agent);
  const records=(result?.data??[]).filter(({info,parts})=>info && (!info.sessionID||info.sessionID===sessionID)
    && owner(info,parts??[])===key);
  if(messageID&&!records.some(record=>record.info.id===messageID))return;
  for(const {info,parts} of records) {
   for(const row of captureRecords(sourceRow(info),parts??[],key,agent))await bridge.trace(sessionID,row.raw,row.sourceId,row.message,key);
  }
 }
 const tool=Object.fromEntries((agent==='opencode-v1'?nativeMcpTools:[]).map(definition=>[definition.nativeName,{
  description:definition.description,
  args:options.schema?openCodeArgs(options.schema,definition.inputSchema):definition.inputSchema.properties,
  async execute(args:unknown,execution:{sessionID:string;messageID:string;callID?:string;abort?:AbortSignal}){
   const snapshot=execution.callID?calls.get(callKey(execution.sessionID,execution.callID)):undefined;
   if(!snapshot||snapshot.tool!==definition.nativeName||snapshot.messageID!==execution.messageID||bridge.currentCreation(execution.sessionID,snapshot.key)?.mcpContext!==snapshot.context)throw new Error('This execution lacks valid host context');
   const result=await mcp.call(definition.name,args,snapshot.context,execution.abort);
   return JSON.stringify(result.structuredContent??{content:result.content,isError:result.isError??false});
  },
 }]));
 return {
  tool,
  async dispose(){calls.clear();await mcp.close();},
  async 'tool.execute.before'(event:{sessionID:string;callID:string;tool:string},_output:{args:unknown}) {
   const id=callKey(event.sessionID,event.callID);calls.delete(id);
   const result=await input.client?.session.messages({path:{id:event.sessionID}});
   const records=result?.data??[];
   const assistant=records.find(record=>record.info?.role==='assistant'
    &&record.parts?.some((part:Data)=>part.type==='tool'&&part.callID===event.callID));
   const key=assistant?.info.parentID;
   if(typeof key!=='string'||typeof assistant?.info.id!=='string'||!records.some(record=>record.info?.role==='user'&&record.info.id===key))return;
   const prepared=bridge.currentCreation(event.sessionID,key);
   const context=Object.hasOwn(tool,event.tool)?prepared?.mcpContext:prepared?.createContext;
   if(context)calls.set(id,Object.freeze({sessionID:event.sessionID,key,context,tool:event.tool,messageID:String(assistant.info.id)}));
  },
  // 1.19.6 supplies callID for native shell tools. PTYs and older hosts without
  // it receive no route; the latest session token cannot identify their turn.
  async 'shell.env'(event:{sessionID?:string;callID?:string;cwd:string},output:{env:Record<string,string|undefined>}) {
   for(const key of routingEnvironmentKeys)output.env[key]=undefined;
   output.env.MEMOS_PM_BIND_CONTEXT='';
   if(!event.sessionID||!event.callID)return;
   const snapshot=calls.get(callKey(event.sessionID,event.callID));
   if(snapshot&&bridge.currentCreation(event.sessionID,snapshot.key)?.createContext===snapshot.context)output.env.MEMOS_PM_BIND_CONTEXT=snapshot.context;
  },
  async 'chat.message'(event:{sessionID:string;messageID?:string},output:{message:Data;parts:Data[]}) {
   if(internalUser(output.message,output.parts))return;
   const id=output.message.id??event.messageID;
   if(typeof id!=='string') throw new Error('OpenCode user message ID missing');
   const records=captureRecords({...sourceRow(output.message),id},output.parts,id,agent);
   await bridge.turn(event.sessionID,id,records,userInputText(records[0]?.message?.content??''));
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
   if(['message.updated','message.part.updated'].includes(event.type)){
    const messageID=p.info?.id??p.part?.messageID;
    if(messageID&&key)await replay(sid,key,messageID);
   }
   if(event.type==='session.created')await bridge.start(sid);
   if(event.type==='session.idle'||(event.type==='session.status'&&p.status?.type==='idle')){await replay(sid,key);if(key)await bridge.dispatch(sid,'turn-end',undefined,key);}
   if(event.type==='session.deleted'){
    await bridge.dispatch(sid,'session-end');parents.delete(sid);
    for(const [id,call] of calls)if(call.sessionID===sid)calls.delete(id);
   }
  },
 };
}
export default async function plugin(input:Input) {
 const sdk='@opencode-ai/plugin';const {tool}=await import(sdk);
 return createHooks(input,undefined,'opencode-v1',{schema:tool.schema});
}
