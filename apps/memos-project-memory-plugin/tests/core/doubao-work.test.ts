import assert from 'node:assert/strict';
import { test } from 'node:test';
import { appendFile, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { createServer, type Server } from 'node:http';
import { createLocalServer } from '../../src/server/http.ts';
import { doubaoSessionsPath } from '../../src/adapters/doubao-work/capture.ts';
import { DoubaoHost } from '../../src/adapters/doubao-work/host.ts';
import { ack, metadata, lifecycle, logName, line } from '../helpers/doubao-log.ts';
import { accountSpaces, PluginService } from '../helpers/configured-service.ts';

const cliEntry = fileURLToPath(new URL('../../src/adapters/doubao-work/cli.ts', import.meta.url));
async function invoke(url: string, dataDir: string, sid: string, aid: string, args: string[], extra: NodeJS.ProcessEnv = {}) {
  try {
    const result = await promisify(execFile)(process.execPath, [cliEntry, ...args], {cwd:'/', env:{
      PATH:process.env.PATH, MEMOS_PM_URL:url, MEMOS_PM_DATA_DIR:dataDir,
      MCP_VM_CONVERSATION_ID:sid, DOUBAO_OFFICE_ANSWER_MESSAGE_ID:aid, ...extra,
    }});
    return JSON.parse(result.stdout);
  } catch (error) {
    const failure = error as {code?:number;stdout?:string};
    if (failure.code !== 1 || !failure.stdout) throw error;
    return JSON.parse(failure.stdout);
  }
}

async function listen(server: Server) {
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const address = server.address();
  assert.ok(address && typeof address === 'object');
  return 'http://127.0.0.1:' + address.port;
}
async function post(url: string, path: string, body: unknown) {
  const response = await fetch(url + path, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  assert.equal(response.status,200);
  return response.json();
}
const closeServer = (server: Server) => new Promise<void>(resolve => server.close(() => resolve()));

async function writeTranscript(home:string,sid:string, requests:[number,string][], rows:object[]) {
  const path = join(doubaoSessionsPath(home),sid,'agents','m_test','system');
  await mkdir(path,{recursive:true});
  await writeFile(join(path,'assignment.md'),'# Assignment\n- Role: main\n- Assigned by: user\n\n'+requests.map(
    ([at,prompt])=>'## ['+new Date(at).toISOString()+'] 需求\n'+prompt+'\n').join('\n'));
  const journal = join(path,'trajectory.jsonl');
  await writeFile(journal,rows.map(row=>JSON.stringify(row)).join('\n')+'\n');
  return journal;
}

test('explicit projects, concurrent sessions and late turns through local HTTP and Mock delivery', async t => {
  const home = await mkdtemp(join(tmpdir(), 'memos-doubao-flow-'));
  const dataDir = join(home, 'memos'), a = join(home, 'selected A'), b = join(home, 'selected B');
  const options = {home,codexRoots:[]};
  let service = new PluginService(dataDir,options);
  let resume!: () => void, arrived!: () => void;
  const delayed = new Promise<void>(done => { resume = done; });
  const received = new Promise<void>(done => { arrived = done; });
  const searches: {query:string; space_ids:string[]}[] = [];
  const uploads: {space_ids:string[]; messages:{role:string; content:string | unknown[]}[]}[] = [];
  const mock = createServer(async (req,res) => {
    let text = ''; for await (const chunk of req) text += chunk;
    const input = JSON.parse(text);
    let data:unknown;
    switch(req.url) {
      case '/get/space': data = {space_id:input.space_id,space_name:input.space_id}; break;
      case '/get/memory': data = {topic_detail_list:[]}; break;
      case '/search/memory':
        if (!input.space_ids) {
          assert.equal(input.query,'unbound');
          assert.equal(req.headers.authorization,undefined);
          data = {memory_detail_list:[]};
          break;
        }
        searches.push(input);
        if (input.query === 'delayed') { arrived(); await delayed; }
        data = {project_detail_list:{topics:[{content:input.space_ids.join(',')}],decisions:[],experiences:[],timelines:[],episodes:[],messages:[]}}; break;
      case '/add/message': uploads.push(input); data = {success:true,task_id:'task-' + uploads.length}; break;
      case '/get/status': data = {status:'completed',task_id:input.task_id}; break;
      default: res.writeHead(404); res.end(); return;
    }
    res.end(JSON.stringify({code:0,data}));
  });
  const mockUrl = await listen(mock);
  let local = createLocalServer(service), url = await listen(local);
  t.after(async () => {
    resume();
    if (local.listening) await closeServer(local);
    service.close(); await closeServer(mock);
    await rm(home,{recursive:true,force:true});
  });
  service.configure({baseUrl:mockUrl,authMode:'none'}); accountSpaces(service, 'alpha','alpha-copy','beta');
  const installed = await fetch(url + '/api/adapters/doubao-work/install', {method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  assert.equal(installed.status,200);
  const {files} = await installed.json() as {files:string[]};
  const skill = await readFile(files.find(path => path.endsWith('/memos-memory/SKILL.md'))!,'utf8');
  assert.match(skill, /doubao-work\/cli\.ts/);
  for (const [root,spaceId] of [[a,'alpha'],[a,'alpha-copy'],[b,'beta']]) {
    await service.bindProject({agentType:'doubao-work',root,spaceId});
  }
  const directory = new DoubaoHost(home).directory;
  await mkdir(directory,{recursive:true});
  const time = Date.now(), log = join(directory,logName(time));
  const open = (sid:string,q:string,aid:string,root:string,at:number,index:number) =>
    ack(sid,q,index) + metadata(sid,root,aid,at) + lifecycle(sid,q,aid);
  await writeFile(log, open('100','201','301',a,time,1) + open('101','202','302',b,time,1)
    + open('102','203','303',a,time,1) + open('103','204','304',join(a,'unbound child'),time,1));
  const query = (sid:string,aid:string,text:string) => invoke(url,dataDir,sid,aid,['search',text]);
  const hits = await Promise.all([query('100','301','A'),query('101','302','B'),query('102','303','also A')]);
  assert.deepEqual(hits.map(hit=>hit.status),['FOUND','FOUND','FOUND']);
  assert.deepEqual(hits.map(hit=>hit.data.content),['项目记忆\nTopics (1)\n- [topics] alpha,alpha-copy','项目记忆\nTopics (1)\n- [topics] beta','项目记忆\nTopics (1)\n- [topics] alpha,alpha-copy']);
  const byQuery = new Map(searches.map(hit=>[hit.query,hit]));
  assert.deepEqual(byQuery.get('A')!.space_ids,['alpha','alpha-copy']);
  assert.deepEqual(byQuery.get('B')!.space_ids,['beta']);
  assert.deepEqual(byQuery.get('also A')!.space_ids,['alpha','alpha-copy']);
  for (const hit of searches) assert.equal(Object.hasOwn(hit,'conversation_id'),false);
  const stored = service.store.row("SELECT id,currentTurnId FROM sessions WHERE agentType='doubao-work' AND nativeSessionId='100'")!;
  const concurrent = service.store.row("SELECT id FROM sessions WHERE agentType='doubao-work' AND nativeSessionId='102'")!;
  assert.notEqual(concurrent.id,stored.id,'concurrent sessions keep distinct local identities despite sharing the cloud Space');
  assert.equal((await post(url,'/api/search',{sessionId:stored.id,conversationId:stored.currentTurnId,query:'raw session IDs'})).status,'CONTEXT_MISSING');
  assert.equal((await query('100','302','wrong session')).status,'CONTEXT_MISSING');
  assert.equal((await query('103','304','unbound')).status,'EMPTY');
  assert.equal(searches.length,3);

  // Titles may arrive after registration, and retained logs can replay older updates.
  const rename = (name: string, version: number) => line({ type: 'log', message: 'Cmd: ConversationUpdate',
    meta: { conversation_id: '100', conversation_info: JSON.stringify({ conversation_id: '100', name, version }) } });
  const title = () => service.store.row("SELECT title FROM sessions WHERE agentType='doubao-work' AND nativeSessionId='100'")?.title;
  assert.equal(title(), null);
  await appendFile(log, rename('新对话', 10) + rename('绑定space', 12) + rename('较旧名称', 11));
  await t.waitFor(async () => {
    await service.refreshSessionTitles();
    assert.equal(title(), '绑定space');
  });

  const oldResponse = query('100','301','delayed');
  await received;
  const next = Date.now();
  await appendFile(log,open('100','205','305',a,next,4));
  resume();
  // A read that was authorized before the next turn can finish only for its original caller.
  const completed = await oldResponse;
  assert.equal(completed.status,'FOUND');
  assert.equal(completed.data.content,'项目记忆\nTopics (1)\n- [topics] alpha,alpha-copy');
  assert.equal(service.store.row("SELECT conversationId FROM recalls WHERE sessionId=? AND query='delayed'", String(stored.id))?.conversationId, stored.currentTurnId);
  assert.equal((await query('100','301','old command')).status,'CONTEXT_MISSING');
  assert.equal((await query('100','305','new command')).status,'FOUND');
  assert.equal(searches.length,5);

  assert.equal((await query('','','missing identity')).status,'CONTEXT_MISSING');
  assert.equal((await invoke(url,dataDir,'100','305',['mcp'])).status,'INVALID_INPUT');
  assert.deepEqual(await service.bindMcpContext({agentType:'doubao-work',nativeSessionId:'100',answerId:'305'}),{context:''});

  const assistant = (content:string) => ({role:'assistant',content});
  await writeTranscript(home,'100',[[time,'A first'],[next,'A second']],[
    {role:'assistant',tool_calls:[{id:'tool-a',type:'function',function:{name:'Bash',arguments:{command:'pwd'}}}]},
    {role:'tool',tool_call_id:'tool-a',content:'selected A'},assistant('A first done'),
    {role:'user',content:'A second'},assistant('A second done'),
  ]);
  const journal = await writeTranscript(home,'101',[[time,'B first']],[{role:'assistant',tool_calls:[
    {id:'tool-b',type:'function',function:{name:'Bash',arguments:{command:'pwd'}}}]}]);
  await appendFile(log,lifecycle('100','205','305',true)+lifecycle('100','201','301',true)+lifecycle('101','202','302',true));
  await t.waitFor(()=>assert.equal(service.store.batches().length,2));
  await appendFile(journal,[{role:'tool',tool_call_id:'tool-b',content:'selected B'},assistant('B done')].map(row=>JSON.stringify(row)).join('\n')+'\n');
  await t.waitFor(()=>assert.equal(service.store.batches().length,3));
  await service.sync();
  const deliveries = () => uploads.map(({space_ids,messages})=>[space_ids.join(','),messages.map(m=>m.content)]).sort();
  const first = ['A first',[],'selected A','A first done'], second = ['A second','A second done'];
  assert.deepEqual(deliveries(),[['alpha',first],['alpha',second],['alpha-copy',first],['alpha-copy',second],
    ['beta',['B first',[],'selected B','B done']]].sort());
  const old = service.store.row("SELECT t.nativeKey FROM sessions s JOIN turns t ON t.id=s.currentTurnId WHERE s.nativeSessionId='100'");
  assert.equal(old?.nativeKey,'205');
  // The service misses the end event while down. Startup replays it from the log.
  await closeServer(local);
  service.close();
  await writeTranscript(home,'102',[[time,'started before restart']],[assistant('finished offline')]);
  await appendFile(log,lifecycle('100','201','301',true)+lifecycle('102','203','303',true));
  await appendFile(log,rename('离线时改名', 13));
  service = new PluginService(dataDir,options);
  await t.waitFor(async () => {
    await service.refreshSessionTitles();
    assert.equal(title(), '离线时改名');
  });
  await t.waitFor(()=>assert.equal(service.store.batches().length,4));
  await service.sync();
  const offline = ['started before restart', 'finished offline'];
  assert.deepEqual(deliveries(), [['alpha',first],['alpha',second],['alpha',offline],
    ['alpha-copy',first],['alpha-copy',second],['alpha-copy',offline],['beta',['B first',[],'selected B','B done']]].sort());
  await appendFile(log,open('104','208','308',a,Date.now(),1));
  local = createLocalServer(service); url = await listen(local);
  assert.equal((await query('104','308','after restart')).status,'FOUND');
  await service.changeAdapter('doubao-work',true);
  assert.equal((await query('104','308','after uninstall')).status,'CONTEXT_MISSING');
  assert.equal(uploads.length,7);
});

test('macOS captures a delayed desktop journal without any host watch notifications', {skip:process.platform!=='darwin'},async t=>{
  const home=await mkdtemp(join(tmpdir(),'doubao-silent-')),root=join(home,'project');
  t.mock.method(DoubaoHost.prototype,'watch',()=>()=>{});
  const service=new PluginService(join(home,'data'),{home,codexRoots:[]});
  t.after(async()=>{await service.stop();await rm(home,{recursive:true,force:true});});
  service.configure({baseUrl:'http://127.0.0.1:1',authMode:'none'});
  accountSpaces(service,'demo');
  await service.changeAdapter('doubao-work',false);
  await service.bindProject({agentType:'doubao-work',root,spaceId:'demo'});
  const dir=new DoubaoHost(home).directory;
  await mkdir(dir,{recursive:true});
  const start=Date.now()+10,end=start+1600;
  const workspace=line({type:'event',eventName:'general_agent_task_param_workspace_changed',meta:{chatId:'100',resWorkspace:root}});
  await writeTranscript(home,'100',[[start+1100,'silent']], [{role:'assistant',content:'done'}]);
  await writeFile(join(dir,logName(end)),workspace+ack('100','201',1)+lifecycle('100','201','301',false,{query_send_timestamp:start})
    +lifecycle('100','201','301',true,{},end));
  await t.waitFor(()=>assert.equal(service.store.batches().length,1),{timeout:8500});
  const rows=service.store.batches()[0].messages;
  assert.deepEqual(rows.map(m=>[m.content,m.chat_time]),[['silent',new Date(start).toISOString()],['done',new Date(end).toISOString()]]);
  await service.doubao.configure();
  assert.equal(service.store.batches().length,1);
});
