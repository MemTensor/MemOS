import { readFile, readdir } from 'node:fs/promises';
import { isAbsolute, join, resolve } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import { setTimeout as delay } from 'node:timers/promises';
import { mcpTools, validateMcpCall } from '../../mcp/tools.ts';
import { createNativeMcp } from '../_shared/native-mcp.ts';
import { object } from '../_shared/transcript.ts';
import { isInjected } from '../_shared/task-trace.ts';
import { workbuddyConfigDir } from './paths.ts';
import { serviceRequest, maxBodyBytes } from '../_shared/client.ts';
import { nativeMemos, memosToolDescription, memosToolSchema } from '../_shared/native-memos-tool.ts';

/** Native call ownership follows the persisted parent chain, never session recency. */
export function workbuddyToolOwner(input:unknown[],sessionId:string,callId:string,cwd:string,tool='memos',args?:unknown){
 const rows=input.map(object),byId=new Map<string,Record<string,any>>();
 for(const row of rows){
  if(typeof row.id!=='string')continue;
  const previous=byId.get(row.id);
  if(previous&&JSON.stringify(previous)!==JSON.stringify(row))return;
  byId.set(row.id,row);
 }
 const calls=[...byId.values()].filter(row=>row.type==='function_call'&&row.callId===callId);
 if(calls.length!==1)return;
 const call=calls[0]!,requestId=object(call.providerData).conversationRequestId;
 if(call.name!=='mcp__memos_project_memory__'+tool||typeof requestId!=='string'||!requestId||call.sessionId!==sessionId||typeof call.cwd!=='string'||resolve(call.cwd)!==resolve(cwd))return;
 if(tool!=='memos'){
  try{
   const recorded=typeof call.arguments==='string'?JSON.parse(call.arguments):call.arguments;
   if(!isDeepStrictEqual(recorded,args))return;
  }catch{return;}
 }
 const seen=new Set<string>();let row:Record<string,any>|undefined=call;
 while(row){
  if(seen.has(row.id)||row.sessionId!==sessionId)return;seen.add(row.id);
  if(row.role==='user'&&!isInjected(row)){
   if(object(row.providerData).conversationRequestId!==requestId||typeof row.cwd!=='string'||resolve(row.cwd)!==resolve(cwd))return;
   return {agentType:'workbuddy',nativeSessionId:sessionId,nativeTurnId:requestId};
  }
  row=typeof row.parentId==='string'?byId.get(row.parentId):undefined;
 }
}

// Mods can be invoked before WorkBuddy flushes the matching call. Only retry the local read.
async function readCall(path:string,callId:string,wait:boolean){
 for(let attempt=0;;attempt++){
  const text=await readFile(path,'utf8');
  const rows=text.endsWith('\n')?text.split('\n').filter(line=>line.trim()).map(line=>JSON.parse(line)):undefined;
  if(!wait||attempt===4||rows?.some(row=>row?.type==='function_call'&&row.callId===callId))return rows;
  await delay(40*2**attempt);
 }
}

async function execute(input:unknown){
 const value=object(input);
 if(value.tool!==undefined&&typeof value.tool!=='string')return {ok:false,status:'INVALID_INPUT',data:null,error:{message:'Invalid MCP tool name'}};
 const tool=value.tool;
 if(tool!==undefined){
  const error=validateMcpCall(tool,value.args);
  if(error)return {ok:false,status:'INVALID_INPUT',data:null,error:{message:error}};
 }
 const missing=()=>tool===undefined?nativeMemos(value.args,''):{ok:false,status:'CONTEXT_MISSING',data:null,error:{message:'This execution lacks valid host context'}};
 if(Object.keys(value).some(key=>!['sessionId','callId','cwd','args','tool'].includes(key))||
  typeof value.sessionId!=='string'||!/^[\w-]+$/.test(value.sessionId)||typeof value.callId!=='string'||
  typeof value.cwd!=='string'||!isAbsolute(value.cwd))return missing();
 const directory=join(await workbuddyConfigDir(),'projects'),sources:unknown[][]=[];
 for(const entry of await readdir(directory,{withFileTypes:true})){
  if(!entry.isDirectory())continue;
  try{
   const rows=await readCall(join(directory,entry.name,value.sessionId+'.jsonl'),value.callId,tool!==undefined);
   if(!rows)return missing();
   sources.push(rows);
  }catch(error){if(object(error).code!=='ENOENT')throw error;}
 }
 const owner=sources.length===1?workbuddyToolOwner(sources[0]!,value.sessionId,value.callId,value.cwd,tool,value.args):undefined;
 if(!owner)return missing();
 const {context}=await serviceRequest<{context?:string}>(tool===undefined?'/api/bind-context':'/api/mcp-bind-context',owner);
 if(tool===undefined)return nativeMemos(value.args,context??'');
 if(!context)return missing();
 const mcp=createNativeMcp('workbuddy');
 try{
  const result=await mcp.call(tool,value.args,context);
  return result.structuredContent??result.content;
 }finally{await mcp.close();}
}

/** Host Mods use their private process API; the model sees only the shared args schema. */
export function workbuddyModule(executable:string,entry:string){return `export function register(on){
 const tools=${JSON.stringify(mcpTools)};
 on('session.start',async($,event,next)=>{
  await $.tool.register({name:'memos',isDeferred:false,description:${JSON.stringify(memosToolDescription)},inputSchema:${JSON.stringify(memosToolSchema)}});
  for(const tool of tools)await $.tool.register({...tool,isDeferred:false});
  return next(event);
 });
 for(const name of ['memos',...tools.map(t=>t.name)])on('tool.call',{tool:name},async($,event)=>{
  if(event.agentId)return {isError:true,result:{content:JSON.stringify({ok:false,status:'CONTEXT_MISSING',data:null,error:{message:'Subagent execution identity is unavailable'}})}};
  const input=name==='memos'?{args:event.input?.args??event.args}:{tool:name,args:event.input??event.args};
  const result=await $.process.run(${JSON.stringify([executable,entry])},{cwd:await $.session.cwd(),stdin:JSON.stringify({sessionId:await $.session.id(),callId:event.tool_use_id,cwd:await $.session.cwd(),...input})});
  return {result:{content:result.stdout}};
 });
}`;}

if(import.meta.main){
 try{
  let input='';for await(const chunk of process.stdin){input+=chunk;if(Buffer.byteLength(input)>maxBodyBytes)throw new Error('Input too large');}
  process.stdout.write(JSON.stringify(await execute(JSON.parse(input)))+'\n');
 }catch{process.stdout.write(JSON.stringify({ok:false,status:'UNAVAILABLE',data:null,error:{message:'MemOS execution context is unavailable'}})+'\n');}
}
