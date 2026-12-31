import test from 'node:test';
import assert from 'node:assert/strict';
import {processHook} from '../../src/adapters/_shared/hooks.ts';

test('Grok compatibility callbacks cannot create a second host, authorize or recall',async()=>{
 const seen:string[]=[];
 const request=Object.assign(async()=>{seen.push('capture');return {} as any;},{
   createContext:async()=>{seen.push('create');return {} as any;}, activation:async()=>{seen.push('activation');return false;}
 });
 for(const agent of ['claude-code','cursor-cli'])for(const event of ['SessionStart','UserPromptSubmit','PreToolUse','Stop']){
  const input={hook_event_name:event,session_id:'native',sessionId:'native',cwd:'/project',prompt:'test'};
  await processHook(agent,input,{env:{GROK_SESSION_ID:'native'},request});
  await processHook(agent,{...input,transcript_path:'/fixtures/agent-home/.grok/agent-host/projects/project/agent-transcripts/native/native.jsonl'},{env:{},request});
 }
 assert.deepEqual(seen,[]);
});
import {DatabaseSync} from 'node:sqlite';
import {mkdtemp,mkdir,writeFile,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {randomUUID} from 'node:crypto';
import {hostShellHook} from '../../src/adapters/_shared/shell.ts';
import {grokToolTurn} from '../../src/adapters/grok-build/index.ts';
import {ShellCalls,mcpCallSignature} from '../../src/server/shell-calls.ts';
import {grokMcpHook,grokMcpRequest} from '../../src/adapters/grok-build/mcp.ts';

test('unified host requires exact active native root, project, session and prompt',async t=>{
 const home=await mkdtemp(join(tmpdir(),'grok-native-'));
 t.after(()=>rm(home,{recursive:true,force:true}));
 const sessionId=randomUUID(),turn=randomUUID(),dir=join(home,'agent-host/sessions',sessionId);
 const transcripts=join(home,'agent-host/projects/p/agent-transcripts',sessionId);
 await mkdir(dir,{recursive:true});await mkdir(transcripts,{recursive:true});
 const transcriptPath=join(transcripts,sessionId+'.jsonl');
 await writeFile(join(dir,'meta.json'),JSON.stringify({sessionId,workspacePaths:['/project']}));
 const user={role:'user',content:[{type:'text',text:'<user_query>\ntest\n</user_query>'}],providerOptions:{cursor:{requestId:turn}}};
 const toolInput={command:'memos space list --scope project'};
 const assistant={role:'assistant',message:{content:[{type:'tool_use',id:'tool',name:'Shell',input:toolInput}]}};
 await writeFile(transcriptPath,[{role:'user',message:{content:user.content}},assistant].map(x=>JSON.stringify(x)).join('\n'));
 const db=new DatabaseSync(join(dir,'session.sqlite'));t.after(()=>db.close());
 db.exec('CREATE TABLE ItemTable(key TEXT PRIMARY KEY,value TEXT); CREATE TABLE cursorDiskKV(key TEXT PRIMARY KEY,value BLOB)');
 db.prepare('INSERT INTO ItemTable VALUES(?,?)').run('agentHost:sessionManifest',JSON.stringify({sessionId,origin:'host-native',manifestVersion:1,latestRootBlobIdHex:'a'.repeat(64)}));
 const put=db.prepare('INSERT OR REPLACE INTO cursorDiskKV VALUES(?,?)');
 put.run('agentKv:blob:'+'b'.repeat(64),Buffer.from(JSON.stringify(user)));
 const root=Buffer.concat([Buffer.from([10,32]),Buffer.alloc(32,187),Buffer.from([162,3,40,10,36]),Buffer.from(turn),Buffer.from([16,1])]);
 const save=()=>put.run('agentKv:blob:'+'a'.repeat(64),root);save();
 const raw={sessionId,cwd:'/project',transcriptPath,toolUseId:'tool',toolName:'run_terminal_command',toolInput};
 const env={GROK_HOME:home,GROK_SESSION_ID:sessionId};
 assert.equal(await grokToolTurn(raw,env),turn);
 for(const change of [{toolUseId:'missing'},{toolInput:{command:'other'}},{cwd:'/other'},{promptId:'foreign'},{tool_use_id:'other'},{agentId:'child'},{toolInputTruncated:true}]){
  assert.equal(await grokToolTurn({...raw,...change},env),undefined);
 }
 assert.equal(await grokToolTurn(raw,{...env,GROK_SESSION_ID:randomUUID()}),undefined);
 await t.test('Shell can omit the verified project directory after reading a Skill',async()=>{
  const writeShell=async(input:Record<string,unknown>)=>writeFile(transcriptPath,[
   {role:'user',message:{content:user.content}},
   {role:'assistant',message:{content:[{type:'tool_use',id:'read',name:'Read',input:{path:'SKILL.md'}}]}},
   {role:'assistant',message:{content:[{type:'tool_use',id:'tool',name:'Shell',input}]}}
  ].map(x=>JSON.stringify(x)).join('\n'));
  await writeShell({...toolInput,working_directory:raw.cwd});
  const promptId=await grokToolTurn(raw,env);
  assert.equal(promptId,turn);
  const calls=new ShellCalls(async identity=>({context:identity.nativeSessionId===sessionId&&identity.nativeTurnId===turn?'verified':''}));
  try{
   const output:any=await hostShellHook('grok-build','PreToolUse',{...raw,promptId},async<T>(_path:string,body:any)=>await calls.register(body) as T);
   const command=output.hookSpecificOutput.updatedInput.command;
   const carrier=JSON.parse(command.match(/^MEMOS_PM_TOOL_CALL='([^']+)' /)[1]);
   const claim={...carrier,args:['space','list','--scope','project']};
   assert.equal((await calls.redeem(claim)).context,'verified');
   assert.equal((await calls.redeem(claim)).context,'');
  }finally{calls.clear();}
  const check=(extra:Record<string,unknown>)=>grokToolTurn({...raw,toolInput:{...toolInput,...extra}},env);
  assert.equal(await check({cwd:'/project/',description:'List bindings'}),turn);
  assert.equal(await check({working_directory:'.'}),turn);
  for(const extra of [{cwd:'/other'},{cwd:'/project',working_directory:'/other'},{cwd:null},
      {working_directory:''},{working_directory:123},{command:'memos space list'},{timeout:100},{extra:true}]){
   assert.equal(await check(extra),undefined,JSON.stringify(extra));
  }
  await writeShell({...toolInput,description:'List bindings'});
  assert.equal(await check({working_directory:'/project'}),turn);
  await writeShell({...toolInput,working_directory:'/other'});
  assert.equal(await check({}),undefined);
  assert.equal(await check({working_directory:'/other'}),undefined);
  await writeShell({...toolInput,working_directory:'/project',cwd:'/other'});
  assert.equal(await check({}),undefined);
 });
 const mcp={...raw,toolName:'memos__search_project_memory',toolInput:{tool_name:'memos__search_project_memory',tool_input:{query:'check'}}};
 for(const part of [
   {name:'mcp__memos__search_project_memory',input:{query:'check'}},
   {name:'CallMcpTool',input:{server:'memos',toolName:'search_project_memory',arguments:{query:'check'}}}
 ]){
  await writeFile(transcriptPath,[{role:'user',message:{content:user.content}},
   {role:'assistant',message:{content:[{type:'tool_use',id:'tool',...part}]}}].map(x=>JSON.stringify(x)).join('\n'));
  assert.equal(await grokToolTurn(mcp,env),turn);
 }
 root[root.length-1]=4;save();
 assert.equal(await grokToolTurn(mcp,env),undefined);
});

test('Grok MCP transport binds once to the exact host invocation and strips correlation before execution',async()=>{
 const calls=new ShellCalls(async input=>({context:input.nativeTurnId==='turn'?'mcp.valid':''}),mcpCallSignature);
 const request=async(path:string,body:any)=>path.endsWith('/register')?calls.register(body):calls.redeem(body);
 const args={query:'same'},toolName='memos__search_project_memory';
 const raw={sessionId:'session',toolUseId:'unique',toolName,toolInput:{tool_name:toolName,tool_input:args}};
 const result=await grokMcpHook('PreToolUse',raw,'turn',request);
 const forwarded=result!.hookSpecificOutput.updatedInput.tool_input;
 assert.equal(JSON.stringify(forwarded).includes('mcp.valid'),false);
 assert.equal(await grokMcpHook('PreToolUse',raw,'turn',request),undefined);
 const read=(params:any)=>grokMcpRequest({method:'tools/call',params:{name:'search_project_memory',arguments:forwarded,_meta:{progressToken:2},...params}},request)!;
 assert.equal(await read({arguments:{...forwarded,query:'other'}}).context(),'');
 assert.equal(await read({_meta:{nativeSessionId:'wrong'}}).context(),'');
 const verified=read({});
 assert.deepEqual(verified.input.params.arguments,args);
 assert.equal(await verified.context(),'mcp.valid');
 assert.equal(await read({}).context(),'');
 calls.clear();
});
