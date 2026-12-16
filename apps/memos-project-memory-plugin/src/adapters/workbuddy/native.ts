import { readFile, readdir } from 'node:fs/promises';
import { isAbsolute, join, resolve } from 'node:path';
import { object } from '../_shared/transcript.ts';
import { isInjected } from '../_shared/task-trace.ts';
import { workbuddyConfigDir } from './paths.ts';
import { serviceRequest, maxBodyBytes } from '../_shared/client.ts';
import { nativeMemos, memosToolDescription, memosToolSchema } from '../_shared/native-memos-tool.ts';

/** Native call ownership follows the persisted parent chain, never session recency. */
export function workbuddyToolOwner(input:unknown[],sessionId:string,callId:string,cwd:string){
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
 if(call.name!=='mcp__memos_project_memory__memos'||typeof requestId!=='string'||!requestId||call.sessionId!==sessionId||typeof call.cwd!=='string'||resolve(call.cwd)!==resolve(cwd))return;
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

async function execute(input:unknown){
 const value=object(input);
 if(Object.keys(value).some(key=>!['sessionId','callId','cwd','args'].includes(key))||
  typeof value.sessionId!=='string'||!/^[\w-]+$/.test(value.sessionId)||typeof value.callId!=='string'||
  typeof value.cwd!=='string'||!isAbsolute(value.cwd))return nativeMemos(value.args,'');
 const directory=join(await workbuddyConfigDir(),'projects'),sources:unknown[][]=[];
 for(const entry of await readdir(directory,{withFileTypes:true})){
  if(!entry.isDirectory())continue;
  try{
   const text=await readFile(join(directory,entry.name,value.sessionId+'.jsonl'),'utf8');
   if(!text.endsWith('\n'))return nativeMemos(value.args,'');
   sources.push(text.split('\n').filter(line=>line.trim()).map(line=>JSON.parse(line)));
  }catch(error){if(object(error).code!=='ENOENT')throw error;}
 }
 const owner=sources.length===1?workbuddyToolOwner(sources[0]!,value.sessionId,value.callId,value.cwd):undefined;
 const context=owner?(await serviceRequest<{context?:string}>('/api/bind-context',owner)).context:'';
 return nativeMemos(value.args,context??'');
}

/** Host Mods use their private process API; the model sees only the shared args schema. */
export function workbuddyModule(executable:string,entry:string){return `export function register(on){
 on('session.start',async($,event,next)=>{
  await $.tool.register({name:'memos',isDeferred:false,description:${JSON.stringify(memosToolDescription)},inputSchema:${JSON.stringify(memosToolSchema)}});
  return next(event);
 });
 on('tool.call',{tool:'memos'},async($,event)=>{
  if(event.agentId)return {isError:true,result:{content:JSON.stringify({ok:false,status:'CONTEXT_MISSING',data:null,error:{message:'Subagent execution identity is unavailable'}})}};
  const result=await $.process.run(${JSON.stringify([executable,entry])},{cwd:await $.session.cwd(),stdin:JSON.stringify({sessionId:await $.session.id(),callId:event.tool_use_id,cwd:await $.session.cwd(),args:event.input?.args??event.args})});
  return {result:{content:result.stdout}};
 });
}`;}

if(import.meta.main){
 try{
  let input='';for await(const chunk of process.stdin){input+=chunk;if(Buffer.byteLength(input)>maxBodyBytes)throw new Error('Input too large');}
  process.stdout.write(JSON.stringify(await execute(JSON.parse(input)))+'\n');
 }catch{process.stdout.write(JSON.stringify({ok:false,status:'UNAVAILABLE',data:null,error:{message:'MemOS execution context is unavailable'}})+'\n');}
}
