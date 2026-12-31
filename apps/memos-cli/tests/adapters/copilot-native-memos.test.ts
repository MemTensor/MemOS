import test from 'node:test';
import assert from 'node:assert/strict';
import { copilotMcpHooks, copilotMemosTool, startCopilot } from '../../src/adapters/copilot-cli/extension/index.ts';
import { memosToolSchema } from '../../src/adapters/_shared/native-memos-tool.ts';
import type { Request } from '../../src/cli/run.ts';

function events(turn='one',call='call-one') {
 return [
  {id:'start',parentId:null,type:'session.start',data:{sessionId:'session',context:{cwd:'/fixture'}}},
  {id:'hs',parentId:'start',type:'hook.start',data:{hookType:'userPromptTransformed',hookInvocationId:turn,input:{sessionId:'session',cwd:'/fixture',timestamp:1}}},
  {id:'he',parentId:'hs',type:'hook.end',data:{hookType:'userPromptTransformed',hookInvocationId:turn,success:true,output:{}}},
  {id:'user',parentId:'he',type:'user.message',data:{messageId:'user-'+turn,content:'question'}},
  {id:'assistant',parentId:'user',type:'assistant.message',data:{originatingMessageId:'user-'+turn,toolRequests:[{toolCallId:call,name:'memos'}]}},
 ];
}
function transport() {
 const calls:Array<{path:string;body:any;headers?:Record<string,string>}>=[];
 const request:Request=async<T>(path:string,body:any,headers?:Record<string,string>)=>{
  calls.push({path,body,headers});
  return (path==='/api/bind-context'?{context:body.context??'private:'+body.nativeTurnId}
   :{ok:true,status:'FOUND',data:{content:'memory',context:'private-response',conversation_id:'source-evidence'},error:null}) as T;
 };
 return {calls,request};
}
const invocation={sessionId:'session',toolCallId:'call-one'};

function followup() {
 const history = events('two', 'call-two');
 return [
  history[0],
  {id:'prior',parentId:'start',type:'user.message',data:{messageId:'user-one',interactionId:'first'}},
  {...history[1],parentId:'prior'}, history[2],
  {...history[3],data:{...history[3].data,interactionId:'second'}},
  {...history[4],data:{...history[4].data,interactionId:'second',originatingMessageId:'user-one'}},
 ];
}

test('Copilot routes native Space listing and MCP to the current submission when the origin lags', async () => {
 const history=followup(), calls:string[]=[];
 const request:Request=async<T>(path:string, body:any, headers?:Record<string,string>)=>{
  calls.push(path);
  if (body.nativeTurnId) assert.equal(body.nativeTurnId,'userPromptTransformed:invocation:two');
  if (path==='/api/spaces/list') {
   assert.deepEqual(body,{scope:'account'});
   assert.equal(headers?.['x-memos-context'],'current-token');
   return {ok:true,status:'LISTED'} as T;
  }
  return {context:'current-token'} as T;
 };
 const call={sessionId:'session',toolCallId:'call-two'};
 const result=await copilotMemosTool(async()=>history,request).handler({args:['space','list','--scope','account']},call);
 assert.equal(JSON.parse(result).status,'LISTED');
 const mcp=await copilotMcpHooks(async()=>history,request).onPreMcpToolCall({serverName:'memos',toolCallId:call.toolCallId},call);
 assert.equal(mcp?.metaToUse.context,'current-token');
 assert.deepEqual(calls,['/api/bind-context','/api/bind-context','/api/spaces/list','/api/mcp-bind-context']);
});

test('Copilot rejects uncertain interaction or origin evidence, including an unrelated branch', async () => {
 for (const change of [
  {interactionId:undefined}, {interactionId:'first'}, {originatingMessageId:'foreign'},
  {originatingMessageId:'user-two', interactionId:'first'},
  {originatingMessageId:'unrelated'},
 ]) {
  const history=followup().map(row=>row?.type==='assistant.message'?{...row,data:{...row.data,...change}}:row);
  const branch={id:'off-branch',parentId:'start',type:'user.message',data:{messageId:'unrelated',interactionId:'other'}};
  const t=transport(),tool=copilotMemosTool(async()=>[...history,branch],t.request);
  const result=await tool.handler({args:['space','list']},{sessionId:'session',toolCallId:'call-two'});
  assert.equal(JSON.parse(result).status,'CONTEXT_MISSING');
  assert.deepEqual(t.calls,[]);
 }
});

test('Copilot refuses a reused interaction or competing submission hooks on the same branch', async () => {
 const history=followup();
 const reused=history.map(row=>row.type==='user.message' && row.id==='prior'
  ? {...row,data:{...row.data,interactionId:'second'}} : row);
 const competing=[
  ...history.slice(0,4),
  {...history[2],id:'extra-start',parentId:'he',data:{...history[2].data,hookInvocationId:'extra'}},
  {...history[3],id:'extra-end',parentId:'extra-start',data:{...history[3].data,hookInvocationId:'extra'}},
  {...history[4],parentId:'extra-end'},history[5],
 ];
 for (const rows of [reused,competing]) {
  const t=transport();
  const result=await copilotMcpHooks(async()=>rows,t.request).onPreMcpToolCall(
   {serverName:'memos',toolCallId:'call-two',_meta:{context:'untrusted'}},{sessionId:'session'});
  assert.equal(result?.metaToUse.context,'');
  assert.deepEqual(t.calls,[]);
 }
});

test('Copilot joins the existing session with native memos and the original MCP hook',async()=>{
 let options:any;const session={async getEvents(){return events();}};
 assert.equal(await startCopilot(async input=>{options=input;return session;}),session);
 assert.equal(typeof options.hooks.onPreMcpToolCall,'function');
 assert.equal(options.tools.length,1);assert.equal(options.tools[0].name,'memos');
 assert.deepEqual(options.tools[0].parameters,memosToolSchema);
 assert.deepEqual(Object.keys(options.tools[0].parameters.properties),['args']);
});

test('Copilot native memos resolves the exact owner and reuses private CLI execution and provenance',async()=>{
 const t=transport(),tool=copilotMemosTool(async()=>events(),t.request);
 const result=JSON.parse(await tool.handler({args:['search','question']},invocation));
 assert.equal(result.status,'FOUND');assert.equal(result.data.conversation_id,'source-evidence');
 assert.doesNotMatch(JSON.stringify(result),/private:/);
 assert.equal(result.data.context,undefined);
 assert.deepEqual(t.calls.map(c=>c.path),['/api/bind-context','/api/bind-context','/api/search']);
 assert.deepEqual(t.calls[0].body,{agentType:'copilot-cli',nativeSessionId:'session',nativeTurnId:'userPromptTransformed:invocation:one'});
 assert.deepEqual(t.calls[2].body,{context:'private:userPromptTransformed:invocation:one',query:'question'});
 await tool.handler({args:['space','list','--scope','account']},invocation);
 assert.equal(t.calls.at(-1)!.headers?.['x-memos-context'],'private:userPromptTransformed:invocation:one');
});

test('Copilot native memos refuses model routing overrides and malformed business input',async()=>{
 const t=transport(),tool=copilotMemosTool(async()=>events(),t.request);
 for(const input of [null,{},[],{args:'search'},{args:['search',5]},{args:['search','q'],context:'forged'},
  {args:['search','q','--context','forged']},{args:['search','q','--session-id','foreign']}]) {
  assert.equal(JSON.parse(await tool.handler(input,invocation)).status,'INVALID_INPUT');
 }
 assert.ok(t.calls.every(call=>call.path==='/api/bind-context'));
});

test('Copilot native memos refuses absent, foreign, duplicate and subagent ownership without personal fallback',async()=>{
 for(const [history,call] of [
  [events(),{sessionId:'session'}],
  [events(),{...invocation,sessionId:'foreign'}],
  [events(),{...invocation,toolCallId:'foreign'}],
  [[],invocation],
  [[...events(),{...events().at(-1)!,id:'duplicate-assistant'}],invocation],
  [events().filter(e=>e.id!=='he'),invocation],
  [events().map(e=>e.type==='assistant.message'?{...e,agentId:'subagent'}:e),invocation],
 ] as const) {
  const t=transport(),tool=copilotMemosTool(async()=>[...history],t.request);
  assert.equal(JSON.parse(await tool.handler({args:['search','q']},call)).status,'CONTEXT_MISSING');
  assert.deepEqual(t.calls,[]);
 }
});

test('Copilot overlapping calls keep their original turn and business args while identity resolution awaits',async()=>{
 let current=events(),release:()=>void=()=>{},entered:()=>void=()=>{};
 const started=new Promise<void>(resolve=>{entered=resolve;}),waiting=new Promise<void>(resolve=>{release=resolve;});
 const t=transport();const request:Request=async<T>(path:string,body:any,headers?:Record<string,string>)=>{
  if(path==='/api/bind-context'&&body.nativeTurnId?.endsWith(':one')){entered();await waiting;}
  return t.request<T>(path,body,headers);
 };
 const tool=copilotMemosTool(async()=>current,request),args=['search','first'];
 const first=tool.handler({args},invocation);await started;
 args[1]='mutated';current=events('two','call-two');
 assert.equal(JSON.parse(await tool.handler({args:['search','second']},{...invocation,toolCallId:'call-two'})).status,'FOUND');
 release();assert.equal(JSON.parse(await first).status,'FOUND');
 assert.deepEqual(t.calls.filter(c=>c.path==='/api/search').map(c=>c.body),[
  {context:'private:userPromptTransformed:invocation:two',query:'second'},
  {context:'private:userPromptTransformed:invocation:one',query:'first'},
 ]);
});

test('Copilot native memos rejects expired tokens and reports service failures without exposing them',async()=>{
 const paths:string[]=[];const request:Request=async<T>(path:string,body:any)=>{
  paths.push(path);return {context:body.context?'':'expired-token'} as T;
 };
 const tool=copilotMemosTool(async()=>events(),request);
 assert.equal(JSON.parse(await tool.handler({args:['search','q']},invocation)).status,'CONTEXT_MISSING');
 assert.deepEqual(paths,['/api/bind-context','/api/bind-context']);
 const unavailable=copilotMemosTool(async()=>{throw new Error('private-token');},request);
 const result=JSON.parse(await unavailable.handler({args:['search','q']},invocation));
 assert.equal(result.status,'UNAVAILABLE');assert.doesNotMatch(JSON.stringify(result),/private-token/);
});
