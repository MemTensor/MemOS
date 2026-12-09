import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Configuration } from '../../src/config/config.ts';
import { PersonalCloud } from '../../src/cloud/personal.ts';

async function setup(t: TestContext) {
  const directory = mkdtempSync(join(tmpdir(), 'pm-personal-cloud-'));
  const calls: { url: string; method: string; authorization?: string; body: Record<string, any> }[] = [];
  let reply = (_url: string, _auth: string | undefined): {status: number; body: unknown} => ({status: 200, body: {code: 0, data: {memory_detail_list: []}}});
  const server = createServer(async (req, res) => {
    let raw = ''; for await (const part of req) raw += part;
    calls.push({url: req.url!, method: req.method!, authorization: req.headers.authorization, body: raw ? JSON.parse(raw) : undefined});
    const response = reply(req.url!, req.headers.authorization);
    res.writeHead(response.status, {'Content-Type': 'application/json'}); res.end(JSON.stringify(response.body));
  });
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const address = server.address(); assert.ok(address && typeof address !== 'string');
  const config = new Configuration(directory);
  Object.assign(config.value, {baseUrl: `http://127.0.0.1:${address.port}/api/openmem/v1`, apiKey: 'fixture-private-key'});
  const client = new PersonalCloud(config);
  t.after(async () => { client.close(); await new Promise<void>(resolve => server.close(() => resolve())); rmSync(directory, {recursive:true,force:true}); });
  return {client, calls, config, respond(fn: typeof reply) { reply = fn; }};
}

test('personal search and pagination accept personal envelopes and never project fields', async t => {
  const f = await setup(t);
  assert.equal((await f.client.execute('search', {query:'hello',conversation_id:'session'})).ok, true);
  assert.deepEqual(f.calls[0].body, {query:'hello',conversation_id:'session',user_id:'memos-cli',memory_limit_number:9,include_preference:true,tool_memory_limit_number:6,skill_limit_number:6});
  assert.equal(f.calls[0].url, '/api/openmem/v1/search/memory');
  assert.equal(f.calls[0].authorization, 'Token fixture-private-key');
  assert.equal((await f.client.execute('list', {page:2,size:3})).ok, true);
  assert.deepEqual(f.calls[1].body, {page:2,size:3,user_id:'memos-cli'});
  for (const call of f.calls) for (const key of ['space_ids','space_id','project_id','allow_memory_view','include_memory_view']) assert.ok(!(key in call.body));
});

test('engineering search and add accept omitted conversation IDs while messages still requires one', async t => {
  const f = await setup(t);
  assert.equal((await f.client.execute('search', { query: 'hello' })).ok, true);
  assert.equal(Object.hasOwn(f.calls[0]!.body, 'conversation_id'), false);
  f.respond(() => ({ status: 200, body: { code: 0, data: { success: true, task_id: 'receipt' } } }));
  assert.equal((await f.client.execute('add', { messages: [{ role: 'user', content: 'remember' }] })).ok, true);
  assert.equal(Object.hasOwn(f.calls[1]!.body, 'conversation_id'), false);
  const before = f.calls.length;
  assert.equal((await f.client.execute('messages', {})).status, 'INVALID_INPUT');
  assert.equal(f.calls.length, before);
});

test('personal add projects long message IDs without changing source messages or retry identity', async t => {
  const f = await setup(t);
  f.respond(() => ({ status: 200, body: { code: 0, data: { success: true, task_id: 'receipt' } } }));
  const messages = [{ id: 'memos:' + 'f'.repeat(64), role: 'user', content: 'fact', chat_time: '2026-12-09T03:49:26Z' },
    { id: 'native-short', role: 'assistant', content: 'confirmed' }];
  const original = structuredClone(messages);
  for (let attempt = 0; attempt < 2; attempt++) assert.equal((await f.client.execute('add', { messages })).ok, true);
  const uploaded = f.calls[0]!.body.messages;
  assert.ok(uploaded[0].id.length <= 36);
  assert.notEqual(uploaded[0].id, original[0]!.id);
  assert.equal(uploaded[0].chat_time, original[0]!.chat_time);
  assert.equal(uploaded[1].id, 'native-short');
  assert.deepEqual(f.calls[1]!.body.messages, uploaded);
  assert.deepEqual(messages, original);
});

test('engineering personal list enforces the fifty-item page limit before making a cloud request', async t => {
  const f = await setup(t);
  assert.equal((await f.client.execute('list', { size: 51 })).status, 'INVALID_INPUT');
  assert.equal(f.calls.length, 0);
  assert.equal((await f.client.execute('list', { size: 50 })).ok, true);
  assert.equal(f.calls[0]!.body.size, 50);
});

test('personal cloud accepts only the engineering numeric zero success envelope', async t => {
  const f = await setup(t);
  for (const response of [
    { code: 200, data: {} }, { code: '0', data: {} }, { code: '200', data: {} },
    { success: true, data: {} }, { data: { task_id: 'task', status: 'completed' } },
    { task_id: 'task', status: 'completed' },
  ]) {
    f.respond(() => ({ status: 200, body: response }));
    const result = await f.client.execute('status', { task_id: 'task' });
    assert.equal(result.ok, false, JSON.stringify(response));
  }
});

test('all personal and knowledge-base routes preserve cloud CLI wire fields and defaults', async t => {
  const f = await setup(t);
  const messages = [{role:'user',content:'hello',chat_time:'2026-12-08T01:02:03Z'}];
  f.respond(()=>({status:200,body:{code:0,data:{success:true,task_id:'receipt'}}}));
  const cases: [string,Record<string,unknown>,string,Record<string,unknown>][] = [
    ['add',{messages,conversation_id:'s'},'/add/message',{messages,conversation_id:'s',user_id:'memos-cli'}],
    ['extract',{messages,conversation_id:'s'},'/extract/memory',{messages,conversation_id:'s',user_id:'memos-cli',extraction_types:['memory','preference']}],
    ['messages',{conversation_id:'s'},'/get/message',{conversation_id:'s',user_id:'memos-cli',message_limit_number:6}],
    ['status',{task_id:'receipt'},'/get/status',{task_id:'receipt'}],
    ['feedback',{feedback_content:'fix',conversation_id:'s'},'/add/feedback',{feedback_content:'fix',conversation_id:'s',user_id:'memos-cli'}],
    ['delete',{memory_ids:['m']},'/delete/memory',{memory_ids:['m']}],
    ['delete',{all:true},'/delete/memory',{user_id:'memos-cli'}],
    ['rerank',{query:'q',documents:['a','b'],top_n:1},'/rerank',{query:'q',documents:['a','b'],top_n:1,model:'memos-reranker-0.6b'}],
    ['chat',{query:'q',conversation_id:'s'},'/chat',{query:'q',conversation_id:'s',user_id:'memos-cli',memory_limit_number:9,preference_limit_number:9}],
    ['kb create',{knowledgebase_name:'k'},'/create/knowledgebase',{knowledgebase_name:'k'}],
    ['kb remove',{knowledgebase_id:'k'},'/delete/knowledgebase',{knowledgebase_id:'k'}],
    ['kb add-file',{knowledgebase_id:'k',file:[{content:'https://example.invalid/a'}]},'/add/knowledgebase-file',{knowledgebase_id:'k',file:[{content:'https://example.invalid/a'}]}],
    ['kb get-file',{file_ids:['f']},'/get/knowledgebase-file',{file_ids:['f']}],
    ['kb list-file',{knowledgebase_id:'k'},'/get/knowledgebase-file',{knowledgebase_id:'k',page:1,page_size:20}],
    ['kb delete-file',{knowledgebase_id:'k',file_ids:['f']},'/delete/knowledgebase-file',{knowledgebase_id:'k',file_ids:['f']}],
  ];
  for (const [command,input,path,body] of cases) {
    const result = await f.client.execute(command,input); assert.equal(result.ok,true,command);
    const call = f.calls.at(-1)!; assert.equal(call.method,'POST'); assert.equal(call.url,'/api/openmem/v1'+path); assert.deepEqual(call.body,body,command);
  }
});

test('origin encodes opaque IDs once without duplicate version segments', async t => {
  const f=await setup(t);
  for(const id of ['opaque/a b?c#d','opaque%2Fa%20b%3Fc%23d']) {
    assert.equal((await f.client.execute('show',{memory_id:id})).ok,true);
    assert.equal(f.calls.at(-1)!.method,'GET');
    assert.equal(f.calls.at(-1)!.url,'/api/openmem/v1/get/memory/opaque%2Fa%20b%3Fc%23d');
  }
});

test('invalid or project-only inputs are rejected before cloud requests', async t => {
  const f=await setup(t);
  for(const [command,input] of [
    ['search',{query:'q',conversation_id:'s',space_ids:['project']}], ['list',{user_id:'other'}], ['status',{task_id:''}],
    ['delete',{}], ['delete',{all:true,memory_ids:['m']}], ['rerank',{query:'q',documents:[]}],
    ['kb add-file',{knowledgebase_id:'k',file:['not-normalized']}], ['messages',{conversation_id:'s',message_limit_number:-1}],
    ['correct',{memory_id:'m'}], ['search',{}], ['list',{size:0}],
  ] as [string,Record<string,unknown>][]) {
    const result=await f.client.execute(command,input); assert.equal(result.ok,false,command); assert.equal(result.status,'INVALID_INPUT',command);
  }
  assert.equal(f.calls.length,0);
});

test('authentication fallback is bounded and prefixed keys are preserved', async t => {
  const f=await setup(t);
  f.respond((_url,auth)=>auth?.startsWith('Token ')?{status:401,body:{message:'rejected'}}:{status:200,body:{code:0,data:{}}});
  assert.equal((await f.client.execute('list',{})).ok,true);
  assert.deepEqual(f.calls.map(c=>c.authorization),['Token fixture-private-key','Bearer fixture-private-key']);
  Object.assign(f.config.value,{apiKey:'Bearer fixture-private-key'});
  assert.equal((await f.client.execute('list',{})).ok,true);
  assert.equal(f.calls.at(-1)!.authorization,'Bearer fixture-private-key');
  f.respond(()=>({status:500,body:{message:'fixture-private-key Bearer fixture-private-key'}}));
  const failure=await f.client.execute('list',{});
  assert.equal(failure.ok,false); assert.ok(!JSON.stringify(failure).includes('fixture-private-key'));
});

test('business errors and malformed responses fail without leaking the key or retrying mutations', async t => {
  const f=await setup(t);
  f.respond(()=>({status:200,body:{code:400,message:'bad fixture-private-key'}}));
  const failure=await f.client.execute('add',{conversation_id:'s',messages:[{role:'user',content:'x'}]});
  assert.equal(failure.ok,false); assert.ok(!JSON.stringify(failure).includes('fixture-private-key')); assert.equal(f.calls.length,1);
  f.respond(()=>({status:200,body:{}}));
  const uncertain=await f.client.execute('add',{conversation_id:'s',messages:[{role:'user',content:'x'}]});
  assert.equal(uncertain.status,'UNCERTAIN'); assert.equal(f.calls.length,2);
});

test('probe follows ping fallbacks and requires an explicit successful API envelope', async t => {
  const f=await setup(t);
  f.respond(url=>url.endsWith('/search/memory')?{status:200,body:{code:0,data:{memory_detail_list:[]}}}:{status:200,body:{html:'gateway'}});
  assert.equal((await f.client.probe()).ok,true);
  assert.deepEqual(f.calls.map(c=>c.url),['/api/openmem/v1/ping/','/api/openmem/v1/ping','/api/openmem/v1/search/memory']);
  assert.deepEqual(f.calls[2].body,{query:'ping',user_id:'memos-cli',memory_limit_number:1});
  f.respond(()=>({status:200,body:{html:'gateway'}}));
  assert.equal((await f.client.probe()).ok,false);
});

test('failed task queries preserve their original cloud status and failure details', async t => {
  const f = await setup(t);
  const response = {code:0,data:{task_id:'failed-task',status:'failed',error:'extraction failed'}};
  f.respond(()=>({status:200,body:response}));
  const result = await f.client.execute('status',{task_id:'failed-task'});
  assert.equal(result.ok,true);
  assert.equal(result.status,'TASK_FAILED');
  assert.deepEqual(result.data,response);
  assert.equal(result.error,null);
});

test('add and feedback require a nonempty task receipt and preserve uncertain responses', async t => {
  const f = await setup(t);
  for(const [command,input] of [
    ['add',{messages:[{role:'user',content:'x'}],conversation_id:'s'}],
    ['feedback',{feedback_content:'fix',conversation_id:'s'}],
  ] as [string,Record<string,unknown>][]) {
    for(const task_id of [undefined,'',' ']) {
      const response = {code:0,data:{success:true,...(task_id === undefined ? {} : {task_id})}};
      f.respond(()=>({status:200,body:response}));
      const result=await f.client.execute(command,input);
      assert.equal(result.ok,false,command); assert.equal(result.status,'UNCERTAIN',command);
      assert.deepEqual(result.data,response); assert.match(result.error!.message,/task_id/);
    }
    const response={code:0,data:{success:true,task_id:'receipt'}};
    f.respond(()=>({status:200,body:response}));
    const result=await f.client.execute(command,input);
    assert.equal(result.ok,true); assert.equal(result.status,'ACCEPTED'); assert.deepEqual(result.data,response);
  }
  assert.equal(f.calls.length,8,'missing receipts must never trigger a second submission');
});

test('one deadline covers both authentication attempts and ordinary response reads', async t => {
  const f=await setup(t);
  const deadlines:number[]=[];
  const signals:AbortSignal[]=[];
  const original=AbortSignal.timeout;
  t.mock.method(AbortSignal,'timeout',(duration:number)=>{deadlines.push(duration);return original(duration);});
  t.mock.method(globalThis,'fetch',async (_url:unknown,init:RequestInit)=>{
    signals.push(init.signal as AbortSignal);
    return signals.length===1 ? new Response('{}',{status:401}) : Response.json({code:0,data:{memory_detail_list:[]}});
  });
  assert.equal((await f.client.execute('list',{})).ok,true);
  assert.deepEqual(deadlines,[15_000]);
  assert.equal(signals.length,2); assert.equal(signals[0],signals[1]);
});

test('each probe step has a five-second deadline', async t => {
  const f=await setup(t);
  const deadlines:number[]=[];
  const original=AbortSignal.timeout;
  t.mock.method(AbortSignal,'timeout',(duration:number)=>{deadlines.push(duration);return original(duration);});
  t.mock.method(globalThis,'fetch',async()=>Response.json({not_an_api:true}));
  assert.equal((await f.client.probe()).ok,false);
  assert.deepEqual(deadlines,[5000,5000,5000]);
});

test('engineering task envelopes retain valid statuses and reject a mismatched task', async t => {
  const f=await setup(t);
  for(const status of ['running','completed','failed']) {
    const response={code:0,data:{task_id:'task',status}};
    f.respond(()=>({status:200,body:response}));
    const result=await f.client.execute('status',{task_id:'task'});
    assert.equal(result.ok,true,JSON.stringify(response)); assert.equal(result.status,status==='failed'?'TASK_FAILED':'SUCCESS'); assert.deepEqual(result.data,response);
  }
  f.respond(()=>({status:200,body:{code:0,data:{task_id:'wrong-task',status:'completed'}}}));
  assert.equal((await f.client.execute('status',{task_id:'task'})).ok,false);
});
