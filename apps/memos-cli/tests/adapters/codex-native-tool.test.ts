import { LOCAL_API_VERSION } from '../../src/runtime/revision.ts';
import test from 'node:test';
import assert from 'node:assert/strict';
import { codexNativeIdentity } from '../../src/adapters/codex-cli/identity.ts';
import { handleMcp } from '../../src/mcp/server.ts';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const meta={threadId:'native-session','x-codex-turn-metadata':{thread_id:'native-session',session_id:'native-session',turn_id:'native-turn'}};
test('Codex identity resolver preserves exact pairs and rejects absent or conflicting native fields',()=>{
 assert.deepEqual(codexNativeIdentity(meta),{agentType:'codex-cli',nativeSessionId:'native-session',nativeTurnId:'native-turn'});
 for(const invalid of [{},{threadId:'s'},{...meta,threadId:'other'},{...meta,'x-codex-turn-metadata':{turn_id:'t',session_id:'other'}}])assert.equal(codexNativeIdentity(invalid),undefined);
});
test('missing or expired context never reaches business execution',async()=>{
 let calls=0;
 const result=await handleMcp({jsonrpc:'2.0',id:1,method:'tools/call',params:{name:'get_memory',arguments:{memory_id:'m'}}},{context:async()=>'',run:async()=>{calls++;}});
 assert.equal(result!.result.isError,true);assert.equal(calls,0);
});
test('shared stdio MCP resolves private Codex metadata and forwards only a named project operation',async t=>{
 const requests:Array<{path:string;body:any}>=[];
 const deadlines:number[]=[];
 const server=createServer(async(req,res)=>{
  let bytes='';for await(const chunk of req)bytes+=chunk;
  if(req.url==='/api/health'){res.end(JSON.stringify({service:'memos-project-memory-plugin',apiVersion:LOCAL_API_VERSION}));return;}
  deadlines.push(Number(req.headers['x-memos-deadline-at']));
  requests.push({path:req.url!,body:JSON.parse(bytes)});
  res.setHeader('content-type','application/json');res.end(JSON.stringify(req.url==='/api/mcp-bind-context'?{context:'private-token'}:{ok:true,status:'FOUND',data:{content:'project answer'},error:null}));
 });
 server.listen(0,'127.0.0.1');await once(server,'listening');const addr=server.address();assert.ok(addr&&typeof addr!=='string');
 const child=spawn(process.execPath,[fileURLToPath(new URL('../../src/mcp/server.ts',import.meta.url))],{env:{PATH:process.env.PATH,MEMOS_PM_URL:`http://127.0.0.1:${addr.port}`},stdio:['pipe','pipe','pipe'],timeout:10000});
 t.after(async()=>{if(child.exitCode===null)child.kill();await new Promise<void>(resolve=>server.close(()=>resolve()));});
 // EOF cancels a pending Codex search. Keep the client connected through the final ping.
 let out='',err='';
 child.stdout.on('data',chunk=>{
  out+=chunk;
  if(out.split('\n').length===5)child.stdin.end();
 });
 child.stderr.on('data',chunk=>err+=chunk);
 child.stdin.write([
  {jsonrpc:'2.0',id:1,method:'initialize',params:{protocolVersion:'2025-03-26'}},
  {jsonrpc:'2.0',id:2,method:'tools/call',params:{name:'search_project_memory',arguments:{query:'question'},_meta:meta}},
  {jsonrpc:'2.0',id:3,method:'tools/call',params:{name:'memos',arguments:{args:['delete','--all']},_meta:meta}},
  {jsonrpc:'2.0',id:4,method:'ping'},
 ].map(row=>JSON.stringify(row)).join('\n')+'\n');
 const [code]=await once(child,'close');assert.equal(code,0,err);
 const replies=out.trim().split('\n').map(line=>JSON.parse(line));assert.equal(replies.length,4);
 assert.match(replies[1].result.content[0].text,/project answer/);assert.equal(replies[2].result.isError,true);assert.deepEqual(replies[3].result,{});
 assert.doesNotMatch(out,/private-token|native-session|native-turn/);
 assert.ok(Number.isSafeInteger(deadlines[0]));
 assert.equal(deadlines[0],deadlines[1]);
 assert.deepEqual(requests,[{path:'/api/mcp-bind-context',body:{agentType:'codex-cli',nativeSessionId:'native-session',nativeTurnId:'native-turn'}},{path:'/api/mcp',body:{name:'search_project_memory',arguments:{query:'question'},context:'private-token'}}]);
});
