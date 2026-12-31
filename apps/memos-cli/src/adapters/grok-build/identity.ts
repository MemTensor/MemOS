import { isDeepStrictEqual } from 'node:util';
import { setTimeout as delay } from 'node:timers/promises';
import { DatabaseSync } from 'node:sqlite';
import { readFile, realpath } from 'node:fs/promises';
import { homedir } from 'node:os';
import { isAbsolute, join, relative, resolve, sep } from 'node:path';
import { transcriptLines } from '../_shared/transcript.ts';

const uuid=/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

// Grok 2.0 session manifest v1 points to a protobuf root. Do not search arbitrary
// bytes for UUIDs: a root can contain previous requests and unrelated identifiers.
function* fields(data:Buffer){
 let offset=0;
 function uint(){
  let n=0;
  for(let i=0;i<10&&offset<data.length;i++){
   const byte=data[offset++]!;
   n+=(byte&127)*2**(7*i);
   if(byte<128)return n;
  }
  throw new Error('Invalid Grok integer');
 }
 while(offset<data.length){
  const tag=uint(),field=Math.floor(tag/8),wire=tag%8;
  if(!Number.isSafeInteger(tag)||!field)throw new Error('Invalid Grok tag');
  if(wire===0){yield {field,value:uint()};continue;}
  const size=wire===2?uint():wire===1?8:wire===5?4:-1;
  if(size<0||size>data.length-offset)throw new Error('Invalid Grok field');
  const value=data.subarray(offset,offset+size);offset+=size;
  if(wire===2)yield {field,value};
 }
}

function activeUser(dir:string,sessionId:string,callId:string,at?:string){
 const db=new DatabaseSync(join(dir,'session.sqlite'),{readOnly:true});
 try{
  const manifest=JSON.parse(String(db.prepare("SELECT value FROM ItemTable WHERE key='agentHost:sessionManifest'").get()?.value));
  if(manifest.sessionId!==sessionId||manifest.origin!=='host-native'||manifest.manifestVersion!==1)return;
  const query=db.prepare('SELECT value FROM cursorDiskKV WHERE key=? AND length(value)<=8388608');
  function blob(id:string){
   if(!/^[0-9a-f]{64}$/.test(id))throw new Error('Invalid Grok blob');
   const value=query.get('agentKv:blob:'+id)?.value;
   if(!(value instanceof Uint8Array))throw new Error('Missing Grok blob');
   return Buffer.from(value);
  }
  const refs:string[]=[];
  let state:Buffer|undefined;
  for(const {field,value} of fields(blob(manifest.latestRootBlobIdHex))){
   if(field===1&&Buffer.isBuffer(value)&&value.length===32)refs.push(value.toString('hex'));
   if(field===52){
    if(state||!Buffer.isBuffer(value))return;
    state=value;
   }
  }
  if(!state)return;
  const turn=new Map<number,number|Buffer>();
  for(const {field,value} of fields(state)){
   if(turn.has(field))return;
   turn.set(field,value);
  }
  const id=turn.get(1),started=turn.get(3);
  if(!Buffer.isBuffer(id)||!uuid.test(id.toString())||turn.get(2)!==1||turn.has(4))return;
  if(typeof started==='number'&&(!at||!(Date.parse(at)>=started)))return;
  for(const ref of refs.reverse()){
   const message=JSON.parse(blob(ref).toString());
   if(Array.isArray(message.content)&&message.content.some((part:any)=>part.toolCallId===callId))return;
   if(message.role!=='user'||!message.providerOptions?.cursor?.requestId)continue;
   if(message.providerOptions.cursor.requestId!==id.toString())return;
   return {id:id.toString(),content:message.content};
  }
 }finally{db.close();}
}

export async function nativeToolTurn(raw:Record<string,any>,env:NodeJS.ProcessEnv){
 const {sessionId,transcriptPath,cwd,toolUseId}=raw;
 if(!uuid.test(sessionId)||env.GROK_SESSION_ID!==sessionId||!toolUseId||raw.toolInputTruncated||
    raw.agentId||raw.agent_id||raw.rootConversationId&&raw.rootConversationId!==sessionId||
    raw.session_id&&raw.session_id!==sessionId||raw.tool_use_id&&raw.tool_use_id!==toolUseId||
    raw.tool_name&&raw.tool_name!==raw.toolName||raw.transcript_path&&raw.transcript_path!==transcriptPath)return;
 const root=await realpath(join(env.GROK_HOME||join(env.HOME||homedir(),'.grok'),'agent-host'));
 const file=await realpath(transcriptPath),parts=relative(root,file).split('/');
 if(parts.length!==5||parts[0]!=='projects'||parts[2]!=='agent-transcripts'||parts[3]!==sessionId||parts[4]!==sessionId+'.jsonl')return;
 const dir=join(root,'sessions',sessionId);
 const meta=JSON.parse(await readFile(join(dir,'meta.json'),'utf8'));
 if(meta.sessionId!==sessionId||!Array.isArray(meta.workspacePaths)||!meta.workspacePaths.some((path:string)=>resolve(path)===resolve(cwd)))return;
 // The transcript is appended before SQLite persists the tool. Allow an in-flight line to finish.
 for(let attempt=0;attempt<4;attempt++){
  if(attempt)await delay(25);
  const text=await toolOwner(file,raw);
  if(!text)continue;
  const user=activeUser(dir,sessionId,toolUseId,raw.timestamp);
  if(!user||[raw.promptId,raw.prompt_id,raw.turn_id,raw.turnId].some(id=>id!==undefined&&id!==user.id))return;
  if(text===query(user.content))return user.id;
  return;
 }
}

function query(parts:any){
 return Array.isArray(parts)&&parts.find(p=>p.type==='text'&&p.text?.includes('<user_query>'))?.text;
}

// Grok can omit the default working directory and description in PreToolUse.
// Validate both sides against the host workspace before comparing execution fields.
function shellArguments(input:unknown,workspace:string){
 if(!input||typeof input!=='object'||Array.isArray(input))return;
 const {cwd,working_directory,description,...execution}=input as Record<string,unknown>;
 if(typeof execution.command!=='string'||!execution.command.trim()||
    (description!==undefined&&typeof description!=='string')||!isAbsolute(workspace))return;
 for(const directory of [cwd,working_directory]){
  if(directory===undefined)continue;
  if(typeof directory!=='string'||!directory.trim()||directory.includes('\0')||
     directory.split(sep).includes('..')||resolve(workspace,directory)!==resolve(workspace))return;
 }
 return execution;
}

async function toolOwner(file:string,raw:Record<string,any>){
 const {toolUseId,toolName,toolInput}=raw;
 let lastUser,matched=false;
 for await(const line of transcriptLines(file)){
  if(!line.trim())continue;
  let entry;
  try{entry=JSON.parse(line);}catch{return;}
  const parts=entry.message?.content;
  if(entry.role==='user'){
   if(matched)return;
   lastUser=parts;
  }
  if(!Array.isArray(parts))continue;
  for(const part of parts){
   if(part.tool_use_id===toolUseId||part.toolCallId===toolUseId)return;
   if(part.id!==toolUseId)continue;
   if(matched||entry.role!=='assistant'||part.type!=='tool_use')return;
   const native=part.input;
   if(toolName==='run_terminal_command'){
    const original=shellArguments(native,raw.cwd),callback=shellArguments(toolInput,raw.cwd);
    if(part.name!=='Shell'||!original||!callback||!isDeepStrictEqual(original,callback))return;
   }else if(part.name==='mcp__'+toolName){
    // PreToolUse sees the wire name. Grok later rewrites this line as CallMcpTool.
    if(!isDeepStrictEqual(native,toolInput?.tool_input))return;
   }else if(part.name!=='CallMcpTool'||native?.server!=='memos'||'memos__'+native.toolName!==toolName||
            !isDeepStrictEqual(native.arguments,toolInput?.tool_input))return;
   matched=true;
  }
 }
 if(matched)return query(lastUser);
}
