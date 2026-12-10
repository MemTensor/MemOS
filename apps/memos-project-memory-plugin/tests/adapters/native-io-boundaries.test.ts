import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { join, relative } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { nativeMemos } from '../../src/adapters/_shared/native-memos-tool.ts';
import type { Request } from '../../src/cli/run.ts';

test('native tools require absolute input files while standalone CLI parsing remains separate', async t => {
 const directory=await mkdtemp(join(tmpdir(),'memos-native-input-'));t.after(()=>rm(directory,{recursive:true,force:true}));
 const path=join(directory,'material.json');await writeFile(path,JSON.stringify({messages:[{role:'user',content:'expected material'}]}));
 const correction=join(directory,'correction.json');await writeFile(correction,JSON.stringify({content:'corrected material',reason:'fixture reason'}));
 const calls:Array<{path:string;body:any}>=[];
 const request:Request=async<T>(path:string,body:any)=>{calls.push({path,body});return(path==='/api/bind-context'?{context:body.context}:{ok:true,status:'ACCEPTED',data:{deliveries:[]},error:null})as T;};
 for(const args of [['add','--input',relative(process.cwd(),path)],['correct','--memory-id','source','--input',relative(process.cwd(),correction)],
  ['--format','json','add','--input',relative(process.cwd(),path)],['--format','text','correct','--memory-id','source','--input',relative(process.cwd(),correction)]]){
  const result=await nativeMemos(args,'token',request);assert.equal(result.status,'INVALID_INPUT');assert.match(result.error!.message,/absolute/);
 }
 assert.equal(calls.length,0);
 assert.equal((await nativeMemos(['add','--input',path],'token',request)).status,'ACCEPTED');
 assert.equal(calls.at(-1)!.body.input.messages[0].content,'expected material');
 assert.equal((await nativeMemos(['correct','--memory-id','source','--input',correction],'token',request)).status,'ACCEPTED');
 assert.match(calls.at(-1)!.body.input.messages[0].content,/corrected material/);
});

test('native MCP rejects CLI stdin forms without consuming its protocol or blocking later calls', {timeout:6000}, async t => {
 const server=createServer(async(req,res)=>{for await(const _ of req){}res.setHeader('content-type','application/json');res.end(JSON.stringify(req.url==='/api/health'?{service:'memos-project-memory-plugin'}:{context:'private-token'}));});
 server.listen(0,'127.0.0.1');await once(server,'listening');const address=server.address();assert.ok(address&&typeof address!=='string');
 const child=spawn(process.execPath,[fileURLToPath(new URL('../../src/adapters/codex-cli/mcp.ts',import.meta.url))],{env:{PATH:process.env.PATH,MEMOS_PM_URL:`http://127.0.0.1:${address.port}`},stdio:['pipe','pipe','pipe']});
 const replies:any[]=[];let partial='',stderr='';child.stderr.on('data',chunk=>stderr+=chunk);child.stdout.on('data',chunk=>{partial+=chunk;let end;while((end=partial.indexOf('\n'))>=0){replies.push(JSON.parse(partial.slice(0,end)));partial=partial.slice(end+1);}});
 t.after(async()=>{if(child.exitCode===null){child.kill();await once(child,'close');}await new Promise<void>(done=>server.close(()=>done()));});
 const write=(input:unknown)=>child.stdin.write(JSON.stringify(input)+'\n');
 write({jsonrpc:'2.0',id:0,method:'initialize',params:{protocolVersion:'2025-03-26'}});
 const cases=[['add','--input','-'],['correct','--memory-id','source','--input','-'],['extract'],['extract','--conversation-id','source'],
  ['--format','json','add','--input','-'],['--format','json','correct','--memory-id','source','--input','-'],['--format','text','extract']];
 for(const [index,args]of cases.entries())write({jsonrpc:'2.0',id:index+1,method:'tools/call',params:{name:'memos',arguments:{args},_meta:{threadId:'native','x-codex-turn-metadata':{thread_id:'native',turn_id:'turn'}}}});
 const ping=cases.length+1;write({jsonrpc:'2.0',id:ping,method:'ping'});
 await t.waitFor(()=>assert.equal(replies.length,cases.length+2,stderr),{timeout:3000});
 for(const id of cases.map((_,index)=>index+1)){const reply=replies.find(value=>value.id===id);assert.equal(reply.result.isError,true);assert.match(reply.result.content[0].text,/stdin/);}
 assert.deepEqual(replies.find(value=>value.id===ping).result,{});
});
