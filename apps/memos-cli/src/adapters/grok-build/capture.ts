import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { open, readdir, stat, unlink } from 'node:fs/promises';
import { homedir } from 'node:os';
import { basename, dirname, isAbsolute, join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { defaultDataDir } from '../../config/config.ts';
import type { AgentEvent, EventResult, TraceInput } from '../types.ts';
import { stageCapture } from '../_shared/capture-inbox.ts';
import { isMemoryActive, serviceRequest, withHookAgent } from '../_shared/client.ts';
import { requestCreateContext } from '../_shared/create-context.ts';
import { hookErrorMessage, processHook, runHook } from '../_shared/hooks.ts';
import { captureInstallation } from '../_shared/installation.ts';
import { object, textField } from '../_shared/transcript.ts';

type ToolHook=NonNullable<Parameters<typeof runHook>[1]>;

function nativeTranscript(raw:Record<string,unknown>){
 const path=textField(raw,'transcript_path','transcriptPath'),session=textField(raw,'sessionId','session_id');
 if(!path||!session||!isAbsolute(path)||raw.transcript_path&&raw.transcriptPath&&raw.transcript_path!==raw.transcriptPath)return;
 const parent=dirname(path);
 if(basename(path)===session+'.jsonl'&&basename(parent)===session&&basename(dirname(parent))==='agent-transcripts')return path;
}

// Grok rewrites the assistant row while tools run. Keep both aliases away from
// the shared snapshot reader until the turn is over.
function deferTranscript(raw:Record<string,unknown>){
 delete raw.transcriptPath;
 delete raw.transcript_path;
}

async function settle(path:string){
 let previous=await stat(path).catch(()=>undefined);
 for(let i=0;i<4;i++){
  await delay(25);
  const next=await stat(path).catch(()=>undefined);
  if(next?.size&&next.ino===previous?.ino&&next.size===previous.size&&next.mtimeMs===previous.mtimeMs)return;
  previous=next;
 }
}

async function deliver(event:AgentEvent){
 const ack=await stageCapture(event);
 if(!await isMemoryActive(event.agentType,event.cwd,event.nativeSessionId))
  return {sessionId:'',conversationId:null,context:'',overview:''};
 const result=await serviceRequest<EventResult>('/api/events',event);
 if(result.captured)await ack?.();
 return result;
}

function withResults(records:TraceInput[],results:TraceInput[]){
 const start=Math.max(0,records.findLastIndex(r=>r.message?.role==='user'));
 const ordered=records.slice(0,start);
 for(const record of records.slice(start)){
  ordered.push(record);
  const parts=record.message?.content;
  if(record.message?.role!=='assistant'||!Array.isArray(parts))continue;
  for(const part of parts.map(object)){
   if(part.type!=='tool_use'||!part.id)continue;
   const index=results.findIndex(r=>r.message?.tool_call_id===part.id);
   if(index<0)continue;
   const [result]=results.splice(index,1);
   ordered.push({...result,nativeTurnId:result.nativeTurnId??record.nativeTurnId});
  }
 }
 // Some failures and host-only tools have no corresponding JSONL block.
 const answer=ordered.findLastIndex(r=>r.message?.role==='assistant'&&
  (!Array.isArray(r.message.content)||!r.message.content.some(p=>object(p).type==='tool_use')));
 ordered.splice(answer<start?ordered.length:answer,0,...results);
 return ordered;
}

// Hooks run in separate processes. Reuse the inbox's atomic, filtered receipts
// in a private directory so the service cannot import a result before its call.
async function pendingTools(dir:string,start:string){
 const inbox=join(dir,'capture-inbox');
 const entries=await readdir(inbox,{withFileTypes:true}).catch(error=>{if(error.code!=='ENOENT')throw error;return [];});
 const pending:{path:string,event:AgentEvent}[]=[];
 for(const entry of entries.filter(e=>e.isFile()&&e.name.endsWith('.json')).sort((a,b)=>a.name.localeCompare(b.name))){
  const path=join(inbox,entry.name);
  const file=await open(path,constants.O_RDONLY|constants.O_NOFOLLOW).catch(error=>{if(error.code!=='ENOENT')throw error;});
  if(!file)continue;
  try{
   const row=JSON.parse(await file.readFile('utf8'));
   if(row.start===start&&row.event?.agentType==='grok-build')pending.push({path,event:row.event});
  }finally{await file.close();}
 }
 return pending;
}

async function capture(raw:Record<string,unknown>,toolHook:ToolHook){
 const event=process.argv[2],name=(textField(raw,'hook_event_name','hookEventName')??event).replaceAll('_','').toLowerCase();
 const session=textField(raw,'sessionId','session_id'),cwd=textField(raw,'cwd','workspaceRoot');
 const start=captureInstallation('grok-build')?.installedAt;
 const key=createHash('sha256').update(JSON.stringify([start,cwd,session])).digest('hex');
 const dir=join(defaultDataDir(),'grok-tools',key);
 const prompt=name==='userpromptsubmit',boundary=prompt||name==='stop'||name==='sessionend';
 const post=name.startsWith('posttooluse');
 const path=nativeTranscript(raw);
 if(path&&boundary&&!prompt)await settle(path);
 const pending=boundary&&start?await pendingTools(dir,start):[];
 if(path&&(!boundary||prompt&&!pending.length))deferTranscript(raw);
 if(pending.length){
  // SessionEnd may omit the path. Only recover a locator for this session.
  const saved=nativeTranscript({...object(pending[0].event.raw),sessionId:session});
  if(saved&&!raw.transcriptPath&&!raw.transcript_path)raw.transcriptPath=saved;
  if(prompt||!path){
   const file=nativeTranscript(raw);
   if(file)await settle(file);
  }
 }
 if(!post&&!pending.length)return processHook('grok-build',raw,{event});
 const request=Object.assign(async(input:AgentEvent)=>{
  if(post){
   await toolHook(name,raw);
   if(path&&start&&await stageCapture({...input,raw:{...object(input.raw),transcriptPath:path}},dir,homedir()))
    return {sessionId:'',conversationId:null,context:'',overview:''};
   return deliver(input);
  }
  const records=input.records??[];
  const submit=prompt?records.pop():undefined;
  // A new prompt can recover a missed Stop. Close the preceding open turn
  // before admitting the new prompt, even if its JSONL user row is present.
  if(prompt){
   if(records.at(-1)?.message?.role==='user')records.pop();
   const last=records.findLastIndex(r=>r.message?.role==='user');
   for(const r of records.slice(Math.max(last,0)))if(r.nativeTurnId?.startsWith('transcript:'))delete r.nativeTurnId;
  }
  const results=pending.flatMap(p=>p.event.records??[]);
  const previous=prompt?{...input,event:'turn-end' as const,turnKey:undefined,nativeTurnId:undefined,
   raw:{createdAt:object(input.raw).createdAt}}:input;
  try{
   const result=await deliver({...previous,records:withResults(records,results)});
   if(result.captured)await Promise.all(pending.map(p=>unlink(p.path).catch(()=>{})));
   return result;
  }finally{
   if(submit)await deliver({...input,records:[submit]});
  }
 },{createContext:requestCreateContext});
 return processHook('grok-build',raw,{event,request});
}

export async function runGrokHook(toolHook:ToolHook){
 if(!process.argv[2]||/^(PreToolUse|SessionStart)$/i.test(process.argv[2])){
  return runHook('grok-build',async(name,input)=>{
   const decision=await toolHook(name,input);
   const raw=object(input);
   if(nativeTranscript(raw))deferTranscript(raw);
   return decision;
  });
 }
 await withHookAgent('grok-build',async()=>{
  try{
   const chunks:Buffer[]=[];
   for await(const chunk of process.stdin)chunks.push(Buffer.from(chunk));
   await capture(JSON.parse(Buffer.concat(chunks).toString('utf8')),toolHook);
  }catch(error){
   console.error('[memos-project-memory]',hookErrorMessage(error));
  }
 });
}
