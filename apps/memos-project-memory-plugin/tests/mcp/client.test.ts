import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { StdioMcpClient } from '../../src/mcp/client.ts';

const server = `
import {createInterface} from 'node:readline';
import {appendFileSync} from 'node:fs';
const send=(id,result)=>process.stdout.write(JSON.stringify({jsonrpc:'2.0',id,result})+'\\n');
createInterface({input:process.stdin}).on('line',line=>{
 const q=JSON.parse(line);appendFileSync(process.argv[1],line+'\\n');
 if(q.method==='initialize')setTimeout(()=>{send(q.id,{protocolVersion:'2025-11-25',capabilities:{tools:{}}});process.stdout.write(JSON.stringify({jsonrpc:'2.0',id:'server-ping',method:'ping'})+'\\n');},30);
 if(q.method==='tools/list')send(q.id,{tools:[{name:'echo',inputSchema:{type:'object'}}]});
 if(q.method!=='tools/call')return;
 if(q.params.name==='disconnect')process.exit(0);
 if(q.params.arguments?.never)return;
 send(q.id,{content:[{type:'text',text:JSON.stringify(q.params)}]});
});`;

async function fixture(t:test.TestContext) {
 const home=await mkdtemp('/tmp/memos-stdio-client-');t.after(()=>rm(home,{recursive:true,force:true}));
 const log=join(home,'wire.jsonl');
 const client=new StdioMcpClient({command:process.execPath,args:['--input-type=module','-e',server,log]});t.after(()=>client.close());
 return {client,requests:async()=> (await readFile(log,'utf8')).trim().split('\n').map(line=>JSON.parse(line))};
}

test('stdio MCP snapshots identity before initialization and sends it outside business arguments',async t=>{
 const f=await fixture(t),metadata={context:'original'},args={query:'same'};
 const pending=f.client.callTool('echo',args,metadata);metadata.context='later';args.query='changed';
 const result=await pending,wire=JSON.parse(result.content[0].text);
 assert.deepEqual(wire,{name:'echo',arguments:{query:'same'},_meta:{context:'original'}});
 assert.deepEqual((await f.client.listTools()).map(tool=>tool.name),['echo']);
 const requests=await f.requests();assert.equal(requests[0].method,'initialize');
 assert.ok(requests.findIndex(row=>row.method==='notifications/initialized')<requests.findIndex(row=>row.method==='tools/call'));
 assert.deepEqual(requests.find(row=>row.id==='server-ping').result,{});
});

test('stdio MCP does not replay disconnected calls, and explicit later calls can reconnect',async t=>{
 const f=await fixture(t);
 await assert.rejects(f.client.callTool('disconnect',{},{}),/connection closed/);
 assert.ok((await f.client.callTool('echo',{query:'later'},{})).content);
 const requests=await f.requests();assert.equal(requests.filter(row=>row.params?.name==='disconnect').length,1);
 assert.equal(requests.filter(row=>row.method==='initialize').length,2);
});

test('stdio MCP cancellation leaves no retry and closing rejects further calls',async t=>{
 const f=await fixture(t);await f.client.listTools();
 const controller=new AbortController();const pending=f.client.callTool('echo',{never:true},{},controller.signal);
 setTimeout(()=>controller.abort(),20);
 await assert.rejects(pending,/cancelled/);
 assert.ok((await f.client.callTool('echo',{query:'after cancel'},{})).content);
 const requests=await f.requests();assert.equal(requests.filter(row=>row.params?.arguments?.never).length,1);
 assert.equal(requests.filter(row=>row.method==='notifications/cancelled').length,1);
 await f.client.close();await assert.rejects(f.client.listTools(),/closed/);
});
