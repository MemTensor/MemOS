import { serviceRequest } from '../../_shared/client.ts';
import { object } from '../../_shared/transcript.ts';
import { nativeMemos, memosToolDescription, memosToolSchema } from '../../_shared/native-memos-tool.ts';
import type { Request } from '../../../cli/run.ts';
import { copilotToolOwner } from '../capture.ts';

async function toolContext(events:()=>Promise<unknown[]>,request:Request,sessionId:unknown,toolCallId:unknown,channel: 'cli' | 'mcp'):Promise<string>{
 if(typeof sessionId!=='string'||!sessionId||typeof toolCallId!=='string'||!toolCallId)return '';
 const owner=copilotToolOwner(await events(),sessionId,toolCallId);
 if(!owner)return '';
 const result=await request<{context?:string}>(channel==='mcp'?'/api/mcp-bind-context':'/api/bind-context',owner);
 return typeof result.context==='string'?result.context:'';
}

/** The SDK owns the session and outgoing MCP metadata; model arguments contain business input only. */
export function copilotMcpHooks(events:()=>Promise<unknown[]>,request:Request=(path,body,headers)=>serviceRequest(path,body,undefined,headers)){return {
 async onPreMcpToolCall(input:Record<string,any>,invocation:{sessionId:string}){
  if(input.serverName!=='memos')return;
  // Never retain a caller's routing fields on an unsuccessful resolution.
  const {context:_context,agentType:_agent,nativeSessionId:_session,nativeTurnId:_turn,sessionId:_sid,toolCallId:_call,tool_use_id:_use,'claudecode/toolUseId':_claude,...metadata}=object(input._meta);
  let context='';
  try{context=await toolContext(events,request,invocation.sessionId,input.toolCallId,'mcp');}
  catch{/* Missing or ambiguous native evidence must not borrow another call's route. */}
  return {metaToUse:{...metadata,agentType:'copilot-cli',context}};
 },
};}

export function copilotMemosTool(events:()=>Promise<unknown[]>,request:Request=(path,body,headers)=>serviceRequest(path,body,undefined,headers)){return {
 name:'memos',description:memosToolDescription,parameters:memosToolSchema,
 async handler(input:unknown,invocation:{sessionId?:unknown;toolCallId?:unknown}):Promise<string>{
  const value=object(input);
  if(Object.keys(value).some(key=>key!=='args')||!Array.isArray(value.args)||value.args.some(arg=>typeof arg!=='string'))
   return JSON.stringify({ok:false,status:'INVALID_INPUT',data:null,error:{message:'Pass only business args as an array of strings'}});
  const args=value.args.slice();
  try{
   const context=await toolContext(events,request,invocation.sessionId,invocation.toolCallId,'cli');
   return JSON.stringify(await nativeMemos(args,context,request));
  }catch{
   return JSON.stringify({ok:false,status:'UNAVAILABLE',data:null,error:{message:'Memory operation is unavailable; retry later'}});
  }
 },
};}

export async function startCopilot(joinSession:(options:Record<string,unknown>)=>Promise<any>){
 let session:any;
 const events=async()=>session?await session.getEvents():[];
 session=await joinSession({hooks:copilotMcpHooks(events),tools:[copilotMemosTool(events)]});
 return session;
}
