import assert from 'node:assert/strict';
import test from 'node:test';
import { mkdtemp, mkdir, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { captureGap } from '../../src/storage/turn-capture.ts';
import { processHook } from '../../src/adapters/_shared/hooks.ts';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { object } from '../../src/adapters/_shared/transcript.ts';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';
import { messageRequest } from '../../src/cloud/upload.ts';
import type { Message } from '../../src/adapters/types.ts';
import { PluginService } from '../helpers/configured-service.ts';
import { captureUploads } from '../helpers/capture-uploads.ts';

const agent = 'claude-code';
const pairs = [
  ['web_search', 'web_search_tool_result', {query:'sample'}, [{type:'web_search_result',url:'https://fixture.invalid',title:'sample'}]],
  ['web_fetch', 'web_fetch_tool_result', {url:'https://fixture.invalid'}, {type:'web_fetch_result',content:{type:'document',source:{type:'text',data:'article'}}}],
  ['code_execution', 'code_execution_tool_result', {code:'print(1)'}, {type:'code_execution_result',stdout:'1',stderr:'',return_code:0,content:[]}],
  ['bash_code_execution', 'bash_code_execution_tool_result', {command:'echo x'}, {type:'bash_code_execution_result',stdout:'partial',stderr:'failed',return_code:1,content:[]}],
  ['text_editor_code_execution', 'text_editor_code_execution_tool_result', {command:'view',path:'test'}, {type:'text_editor_code_execution_view_result',content:'editor body'}],
  ['tool_search_tool_regex', 'tool_search_tool_result', {pattern:'read'}, {type:'tool_search_tool_search_result',tool_references:[{type:'tool_reference',tool_name:'read'}]}],
  ['new_lookup', 'new_lookup_tool_result', {key:'test'}, {content:'nested tool output'}],
] as const;
const call = (i: number) => ({type:'server_tool_use',id:'srvtoolu_'+i,name:pairs[i][0],input:pairs[i][2]});
const result = (i: number) => ({type:pairs[i][1],tool_use_id:call(i).id,content:pairs[i][3]});
const connectors = ['east','west','north'].map((server_name,i) => {
  const id = 'mcptoolu_'+i;
  return {
    use: {type:'mcp_tool_use',id,server_name,name:'lookup',input:{key:i}},
    result: {type:'mcp_tool_result',tool_use_id:id,is_error:i===1,content:i===2?[]:[{type:'text',text:i===1?'denied':'found'}]},
  };
});

for (const mode of ['live','history']) test('Claude '+mode+' retains server operations, their order and original clocks', async t => {
  const home = await mkdtemp(join(tmpdir(),'claude-server-'));
  const service = new PluginService(home,{home,codexRoots:[]});
  t.after(async () => { service.close(); await rm(home,{recursive:true,force:true}); });
  const {uploads,call:send} = captureUploads();
  service.cloud.call = send;
  service.configure({authMode:'none'});
  const {scopeId} = service.store.bindProject('Claude',home,'space',service.config.value.baseUrl,agent);
  const dir = join(home,'.claude','projects','fixture'), path = join(dir,'s.jsonl');
  await mkdir(dir,{recursive:true});
  const start = Date.now() + (mode === 'live' ? 10000 : -60000);
  const assistant = (content: unknown[]) => ({type:'assistant',message:{role:'assistant',content}});
  const rows = [
    {type:'user',promptId:'p',message:{role:'user',content:'question'}},
    ...pairs.flatMap((_,i) => [assistant([call(i)]),assistant([result(i)])]),
    ...connectors.flatMap(pair => [assistant([pair.use]),assistant([pair.result])]),
    {type:'assistant',message:{role:'assistant',content:[{type:'text',text:'done'}],stop_reason:'end_turn'}},
    {type:'system',subtype:'stop_hook_summary'},
  ].map((row,i) => ({...row,sessionId:'s',cwd:home,uuid:'m'+i,timestamp:new Date(start+i).toISOString()}));
  await writeFile(path,rows.map(row=>JSON.stringify(row)).join('\n')+'\n');
  let wire: Message[];
  if (mode === 'live') {
    for (const hook_event_name of ['UserPromptSubmit','Stop']) await processHook(agent,{
      session_id:'s',cwd:home,prompt_id:'p',hook_event_name,transcript_path:path,
      ...(hook_event_name==='Stop'?{last_assistant_message:'done'}:{prompt:'question'}),
    },{request:event=>service.event(event)});
    await service.sync();
    wire = uploads.flatMap(body=>body.messages);
  } else {
    const cutoff = new Date().toISOString();
    const {turns} = await service.history.selectTurns(scopeId,new Date(start-1000).toISOString(),cutoff,1);
    const {records} = await service.history.materializeSelected(scopeId,turns,cutoff);
    Array.from(service.deliveries.sessionHistoryBatches(scopeId,'space','s',records));
    wire = service.store.batches().flatMap(b=>messageRequest('test',{id:b.sessionId,agentType:agent},'space',b.messages).messages);
  }
  assert.deepEqual(wire.map(m=>m.role),['user',...[...pairs,...connectors].flatMap(()=>['assistant','tool']),'assistant']);
  assert.deepEqual(wire.map(m=>m.chat_time),rows.slice(0,-1).map(r=>r.timestamp));
  assert.doesNotMatch(JSON.stringify(wire.filter(m=>m.role==='assistant')),/editor body/);
  for (const [i,[name,,input,output]] of pairs.entries()) {
    assert.deepEqual(wire[2*i+1].tool_calls,[{id:call(i).id,type:'function',function:{name,arguments:JSON.stringify(input)}}]);
    assert.equal(wire[2*i+2].tool_call_id,call(i).id);
    assert.deepEqual(JSON.parse(String(wire[2*i+2].content)),output);
  }
  for (const [i,{use,result}] of connectors.entries()) {
    const index = 1 + 2*(pairs.length+i);
    assert.deepEqual(wire[index].tool_calls,[{id:use.id,type:'function',function:{
      name:'mcp__'+use.server_name+'__lookup',arguments:JSON.stringify(use.input),
    }}]);
    assert.equal(wire[index+1].tool_call_id,use.id);
    if (result.is_error) assert.deepEqual(JSON.parse(String(wire[index+1].content)),{is_error:true,content:result.content});
    else assert.equal(wire[index+1].content,result.content.length?'found':'[]');
  }
});

test('Claude keeps mixed block order, explicit server errors and ordinary calls without interpreting usage', () => {
  const usage = {server_tool_use:{web_search_requests:2,web_fetch_requests:1}};
  const error = {type:'web_search_tool_result_error',error_code:'invalid_tool_input'};
  const project = (content:unknown[]) => {
    const record = normalizeTaskTrace(agent,{sourceId:'source',raw:{
      type:'assistant',timestamp:'2026-12-01T00:00:00.000Z',message:{role:'assistant',id:'msg',content,usage},
    }});
    assert.ok(record);
    return filterUploadTraces([record],agent).map(r=>r.message!);
  };
  const text = {type:'text',text:'answer'};
  assert.deepEqual(project([text]).map(m=>[m.content,m.tool_calls]),[['answer',undefined]]);
  const wire = project([call(0),{...result(0),content:error},text,{type:'tool_use',name:'WebSearch',id:'local',input:{query:'test'}}]);
  assert.deepEqual(wire.map(m=>m.role),['assistant','tool','assistant']);
  assert.equal(object(wire[0].tool_calls?.[0]).id,call(0).id);
  assert.equal(wire[1].tool_call_id,call(0).id);
  assert.deepEqual(JSON.parse(String(wire[1].content)),{is_error:true,content:error});
  assert.equal(wire[2].content,'answer');
  assert.equal(object(wire[2].tool_calls?.[0]).id,'local');
  assert.equal(new Set(wire.map(m=>m.id)).size,3);
  assert.ok(wire.every(m=>m.chat_time==='2026-12-01T00:00:00.000Z'));
  const [east,west] = connectors;
  const parallel = project([east.use,west.use,west.result,{...east.result,content:[]}]);
  assert.deepEqual(parallel[0].tool_calls?.map(c=>object(c).id),[east.use.id,west.use.id]);
  assert.deepEqual(parallel.slice(1).map(m=>m.tool_call_id),[west.use.id,east.use.id]);
  assert.equal(parallel[2].content,'[]');
  const ordinary = {type:'tool_use',id:'toolu_local',name:'mcp__local__lookup',input:{key:5}};
  const mixed = project([connectors[0].use,connectors[0].result,text,ordinary]);
  assert.deepEqual(mixed.map(m=>m.role),['assistant','tool','assistant']);
  assert.equal(mixed[1].tool_call_id,connectors[0].use.id);
  assert.equal(mixed[2].content,'answer');
  assert.deepEqual(mixed[2].tool_calls,project([ordinary])[0].tool_calls);
  assert.equal(object(object(mixed[2].tool_calls?.[0]).function).name,ordinary.name);
});

test('a new Claude server result requires exactly one matching call and real clocks within the turn', () => {
  const n = pairs.length - 1;
  const normalize = (block: object, timestamp: string | null = '2026-12-01T00:00:00Z') => normalizeTaskTrace(agent, {
    sourceId: 'e', raw: {timestamp}, message: {role:'assistant',content:[block]},
  })!.message!;
  const user = {role:'user', content:'question'}, answer = {role:'assistant', content:'answer'};
  const check = (...messages: Message[]) => captureGap([user, ...messages, answer]);
  const before = normalize(call(n)), after = normalize(result(n));
  assert.equal(check(before, after), null);
  for (const rows of [[after], [after, before], [before, after, after], [before, before, after],
    [normalize({...call(n),name:'another'}), after], [normalize(call(n), null), after],
    [before, normalize(result(n), null)], [before, normalize({...result(n),tool_use_id:undefined})],
    [before, normalize({...result(n),content:null})]]) assert.ok(check(...rows));
  const wire = filterUploadTraces([before, after].map((message, i) => ({message, raw:{}, sourceId:String(i)})),agent);
  assert.deepEqual(wire.map(row => row.message!.role), ['assistant','tool']);
  assert.doesNotMatch(JSON.stringify(wire.map(row => row.message)), /new_lookup_tool_result/);
});

test('Cowork applies the same protocol to Claude server results', () => {
  const n = pairs.length - 1;
  const record = normalizeTaskTrace('claude-cowork', {sourceId:'test',raw:{timestamp:'2026-12-01T00:00:00Z'},
    message:{role:'assistant',content:[call(n),result(n)]}})!;
  assert.deepEqual(filterUploadTraces([record],'claude-cowork').map(row => row.message!.role), ['assistant','tool']);
});
