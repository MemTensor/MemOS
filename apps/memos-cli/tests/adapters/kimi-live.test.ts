import test from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { createServer, type Server } from 'node:http';
import { mkdtemp, mkdir, writeFile, readFile, rm, realpath, symlink } from 'node:fs/promises';
import { join, delimiter } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { createLocalServer } from '../../src/server/http.ts';
import { installAdapter } from '../../src/adapters/installer.ts';
import { PluginService, accountSpaces } from '../helpers/configured-service.ts';

async function listen(server:Server) {
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const addr=server.address();
  assert.ok(addr && typeof addr==='object');
  return 'http://127.0.0.1:'+addr.port;
}

// Opt in with a local Kimi executable. No model, cloud credentials or user configuration required.
test('Kimi Code CLI runs two native turns through Bash and MCP with exact host identity and clocks',
  {skip:!process.env.KIMI_TEST_BIN,timeout:90000},async t=>{
  const home=await realpath(await mkdtemp(join(tmpdir(),'kimi-live-')));
  const cwd=join(home,'work'), root=join(home,'.kimi-code');
  await mkdir(cwd); await mkdir(root);
  const service=new PluginService(join(home,'.memos-project-memory'),{home,codexRoots:[]});
  const api=createLocalServer(service);
  let step=0,turn=0;
  const results:string[]=[];
  const model=createServer(async(req,res)=>{
    const parts=[];
    for await (const chunk of req) parts.push(chunk);
    const input=JSON.parse(Buffer.concat(parts).toString());
    const last=input.messages.at(-1);
    if (last.role==='tool') results.push(last.content);
    const actions=[
      ['Bash',{command:"which memos; memos add 'cli-check' --format json 2>&1 | head -c 2000",description:'Check identity rejection'}],
      ['Bash',{command:"memos add 'cli-check' --format json",description:'Run the local test'}],
      ['mcp__memos__add_conclusions',{conclusions:['mcp-check']}],
    ] as const;
    const action=actions[step++];
    const delta=action ? {role:'assistant',tool_calls:[{index:0,id:'call_'+turn+'_'+step,type:'function',
      function:{name:action[0],arguments:JSON.stringify(action[1])}}]} : {role:'assistant',content:'KIMI_DONE_'+turn};
    res.writeHead(200,{'content-type':'text/event-stream'});
    for (const chunk of [{delta,finish_reason:null},{delta:{},finish_reason:action?'tool_calls':'stop'}])
      res.write('data: '+JSON.stringify({id:'chatcmpl-test',object:'chat.completion.chunk',created:1,model:'gpt-4o',
        choices:[{index:0,...chunk}]})+'\n\n');
    res.end('data: [DONE]\n\n');
  });
  t.after(async()=>{
    api.close();model.close();await service.stop();
    await rm(home,{recursive:true,force:true});
  });
  const url=await listen(api), provider=await listen(model);
  const cli=fileURLToPath(new URL('../../src/cli/index.ts',import.meta.url));
  await writeFile(join(home,'memos'),'#!/bin/sh\nexec "'+process.execPath+'" "'+cli+'" "$@"\n',{mode:0o755});
  const env={HOME:home,KIMI_CODE_HOME:root,MEMOS_PM_URL:url,PATH:home+delimiter+process.env.PATH,
    LANG:'en_US.UTF-8',SHELL:'/bin/bash',TERM:'dumb',DO_NOT_TRACK:'1',NO_PROXY:'127.0.0.1'};
  await writeFile(join(root,'config.toml'),[
    'default_model = "test"','[providers.local]','type = "openai"','api_key = "fixture"',
    'base_url = "'+provider+'/v1"','[models.test]','provider = "local"','model = "gpt-4o"','max_context_size = 128000',''
  ].join('\n'));
  // Probe the same binary that will run the test, even if PATH has a different Kimi.
  await symlink(await realpath(process.env.KIMI_TEST_BIN!),join(home,'kimi'));
  const previousPath=process.env.PATH;
  try {
    process.env.PATH=env.PATH;
    await installAdapter('kimi-code',{home,cwd});
  } finally { process.env.PATH=previousPath; }
  service.configure({apiKey:'fixture'});
  accountSpaces(service,'bound');
  service.store.bindProject('test',cwd,'bound',service.config.value.baseUrl,'kimi-code');
  const writes:any[]=[], queries:string[]=[];
  service.cloud.call=async <T>(endpoint:string,body:any,identity:any)=>{
    if(endpoint==='add/message'){writes.push({body,identity});return {task_id:'task-'+writes.length} as T;}
    if(endpoint==='search/memory')queries.push(body.query);
    return {content:'test recall'} as T;
  };
  service.cloud.callRaw=async<T>()=>({project_detail_list:{}}) as T;
  let session='';
  for (turn=0;turn<2;turn++){
    step=0;
    const args=[...(session?['--session',session]:[]),'-p','Test invocation '+turn];
    const {stdout}=await promisify(execFile)(process.env.KIMI_TEST_BIN!,args,{cwd,env,timeout:35000});
    assert.match(stdout,/KIMI_DONE_/);
    const index=JSON.parse((await readFile(join(root,'session_index.jsonl'),'utf8')).trim().split('\n').at(-1)!);
    session=index.sessionId;
    assert.equal(results.length,3*(turn+1),stdout);
    assert.match(results.at(-3)!,/CONTEXT_MISSING.*Use a standalone/);
    assert.doesNotMatch(results.at(-3)!,/retry|fails again/i);
    for(const result of results.slice(-2))assert.match(result,/ACCEPTED/,result);
    // Use the same gap scan as the local service when Kimi exits before Stop.
    await service.history.recoverNative(true);
    const turns=service.store.rows('SELECT t.id,t.completedAt,s.id AS sessionId,s.nativeSessionId FROM turns t JOIN sessions s ON s.id=t.sessionId ORDER BY t.rowid');
    assert.equal(turns.length,turn+1);
    const current=turns[turn]!;
    assert.ok(current.completedAt);
    assert.equal(current.nativeSessionId,session);
    assert.equal(writes.length,2*(turn+1));
    for (const {identity} of writes.slice(-2)){
      assert.equal(identity.agentType,'kimi-code');
      assert.equal(identity.spaceId,'bound');
      assert.equal(identity.sessionId,current.sessionId);
      assert.equal(identity.conversationId,current.id);
    }
    const wire=(await readFile(join(index.sessionDir,'agents/main/wire.jsonl'),'utf8')).trim().split('\n').map(l=>JSON.parse(l));
    const prompts=wire.filter(r=>r.message?.origin?.kind==='user');
    assert.match(JSON.stringify(prompts.at(-1)),/standalone shell command without chaining/);
    const times=wire.filter(r=>r.message?.origin?.kind==='user'||['tool.call','tool.result'].includes(r.event?.type)||r.event?.part?.type==='text').map(r=>new Date(r.time).toISOString());
    const messages=service.store.rows('SELECT message FROM traces ORDER BY id').map(r=>JSON.parse(String(r.message)));
    assert.deepEqual(messages.map(m=>m.chat_time),times);
    assert.deepEqual(messages.slice(-8).map(m=>m.role),['user','assistant','tool','assistant','tool','assistant','tool','assistant']);
    assert.doesNotMatch(JSON.stringify(messages),/memos-usage-guidance|system-reminder|MEMOS_PM_BIND_CONTEXT/);
  }
  assert.deepEqual(queries,['Test invocation 0','Test invocation 1']);
});
