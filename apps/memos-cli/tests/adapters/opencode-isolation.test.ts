import assert from 'node:assert/strict';
import { linkSync, mkdirSync, mkdtempSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test, { type TestContext } from 'node:test';
import { discoverProjectCatalog, discoverProjects } from '../../src/adapters/projects.ts';
import { HistoryService } from '../../src/server/history.ts';
import { Store } from '../../src/storage/store.ts';
import { createHooks } from '../../src/adapters/opencode-v1/extension/index.ts';
import { createPlugin } from '../../src/adapters/opencode-v2/extension/index.ts';
import type { AgentEvent } from '../../src/adapters/types.ts';

const at = Date.now()-60_000, cutoff = '2099-01-01';
const scope = (major: number) => ({agentType:'opencode-v'+major, id:'scope'});
const content = (text: string) => ({type:'text',text});
function fixture(t: TestContext, major: number) {
  const home = mkdtempSync(join(tmpdir(),'opencode-ownership-'));
  const dir = join(home,'.local/share/opencode');
  mkdirSync(dir,{recursive:true});
  const path = join(dir,'opencode.db');
  const db = new DatabaseSync(path), store = new Store(':memory:',undefined,home), history = new HistoryService(store,{home});
  t.after(()=>{history.close(); db.close(); store.close(); rmSync(home,{recursive:true,force:true});});
  const table = major===1 ? 'session' : 'session_v2';
  db.exec(`CREATE TABLE project(id,name,worktree,time_updated);
    INSERT INTO project VALUES('p','owned','/fixture',1);
    CREATE TABLE ${table}(id,directory,version,project_id,parent_id);
    INSERT INTO ${table} VALUES('s','/fixture','${major}.1.0','p',NULL);`);
  if (major===1) db.exec('CREATE TABLE message(id,session_id,time_created,data); CREATE TABLE part(id,message_id,session_id,time_created,data)');
  else db.exec('CREATE TABLE session_message(id,session_id,type,seq,time_created,data)');
  for(const [index,role] of ['user','assistant'].entries()){
    const id = index?'a':'u', time = {created:at+index,...(index?{completed:at+10}:{})};
    const text = 'own '+role;
    if(major===1){
      db.prepare('INSERT INTO message VALUES(?,?,?,?)').run(id,'s',at+index,JSON.stringify({role,time,parentID:index?'u':undefined}));
      db.prepare('INSERT INTO part VALUES(?,?,?,?,?)').run(id+'1',id,'foreign',at+index,JSON.stringify(content('not ours')));
      db.prepare('INSERT INTO part VALUES(?,?,?,?,?)').run(id+'2',id,'s',at+index,JSON.stringify(content(text)));
    } else {
      db.prepare('INSERT INTO session_message VALUES(?,?,?,?,?,?)').run(id,'s',role,index,at-index,JSON.stringify({time,content:[content(text)]}));
    }
  }
  const source = {path,nativeSessionId:'s',cwd:'/fixture'};
  const read = (version: number, selected = source) => [...history['openCodeTurns'](scope(version),selected,cutoff)];
  const sources = async (version: number) => {
    const result=[];
    for await (const item of history['fileSources'](scope(version).agentType,()=>true)) result.push(item);
    return result;
  };
  return {home,db,table,source,read,sources,store,history};
}

for(const major of [1,2]) {
  test('OpenCode v'+major+' owns its project catalog, messages and native clocks exclusively',async t=>{
    const {home,read,sources,source}=fixture(t,major), other=3-major;
    assert.equal((await sources(major)).length,1);
    assert.equal((await discoverProjectCatalog(scope(major).agentType,{home}))?.[0].name,'owned');
    const [turn]=read(major);
    assert.deepEqual(turn.records.map(r=>[r.message?.content,r.message?.chat_time]),['user','assistant'].map((role,i)=>['own '+role,new Date(at+i).toISOString()]));
    assert.deepEqual(await sources(other),[]);
    assert.deepEqual(read(other),[]);
    assert.deepEqual(read(major,{...source,cwd:'/elsewhere'}),[]);
    assert.deepEqual(await discoverProjects(scope(other).agentType,{home}),[]);
    assert.deepEqual(await discoverProjectCatalog(scope(other).agentType,{home})??[],[]);
  });
  test('OpenCode v'+major+' refuses wrong major, migrated data and a replaced database',async t=>{
    const {db,table,source,sources,read}=fixture(t,major);
    const [original]=await sources(major);
    db.exec(`UPDATE ${table} SET version='${3-major}.0.0'`);
    assert.deepEqual(await sources(major),[]);
    assert.deepEqual(read(major),[]);
    db.exec(`UPDATE ${table} SET version='${major}.1.0'; CREATE TABLE ${major===1?'session_v2':'session'} AS SELECT * FROM ${table}`);
    assert.deepEqual(await sources(major),[]);
    assert.deepEqual(read(major),[]);
    db.exec('DROP TABLE '+(major===1?'session_v2':'session'));
    const replacement=source.path+'.new';
    db.prepare('VACUUM INTO ?').run(replacement);
    renameSync(replacement,source.path);
    assert.deepEqual(read(major,original),[]);
    assert.equal((await sources(major)).length,1);
  });
}

test('Kilo delegation stays on the user record and only attachment types and counts leave the adapter',async t=>{
  const store=new Store(':memory:');t.after(()=>store.close());
  const session=store.registerSession({agentType:'kilo-cli',nativeSessionId:'s',cwd:'/fixture'});
  const parts=[content('request'),{type:'subtask',agent:'worker',description:'delegated',variant:'review',prompt:'private instructions'}];
  const file={type:'file',mime:'application/pdf',filename:'private.pdf',url:'file:///private.pdf'};
  const events:AgentEvent[]=[];
  const hooks=await createHooks({directory:'/fixture',client:{session:{messages:async()=>({data:[
    {info:{role:'user',id:'u',time:{created:at}},parts},
    {info:{role:'assistant',id:'a',parentID:'u',time:{created:at+1}},parts:[{type:'tool',tool:'future',callID:'c',state:{status:'completed',input:{},output:'ok',attachments:[file,file],time:{start:at+2,end:at+3}}}]}
  ]})}}},async event=>{events.push(event);return {sessionId:'s',conversationId:'u',context:'',overview:''};},'kilo-cli');
  await hooks['chat.message']({sessionID:'s'},{message:{id:'u',role:'user',time:{created:at}},parts});
  await hooks.event({event:{type:'session.idle',properties:{sessionID:'s'}}});
  const records=[...new Map(events.flatMap(e=>e.records??[]).map(r=>[r.sourceId,r])).values()];
  const wire=store.uploadTraces(session.id,records).map(r=>r.message!);
  assert.deepEqual(wire.map(m=>m.role),['user','assistant','tool']);
  assert.match(String(wire[0].content),/worker.*delegated.*review/);
  assert.match(String(wire[2].content),/application\/pdf/);
  assert.match(String(wire[2].content),/2/);
  assert.equal(wire[2].chat_time,new Date(at+3).toISOString());
  assert.doesNotMatch(JSON.stringify(records),/private/);
});
test('OpenCode v2 failed event retains error and partial output in one result',async t=>{
  const store=new Store(':memory:');t.after(()=>store.close());
  const session=store.registerSession({agentType:'opencode-v2',nativeSessionId:'s',cwd:'/fixture'});
  const events:AgentEvent[]=[], hooks=new Map<string, (input:Record<string,unknown>)=>void|Promise<void>>();
  let start!:()=>void, done!:()=>void;const ready=new Promise<void>(r=>start=r), finished=new Promise<void>(r=>done=r);
  async function* stream(){
    await ready;
    for(const [name,extra] of [['inbox.delivered',{inboxID:'u'}],['step.started',{started:at}],['tool.input.started',{id:'c',name:'shell'}],
      ['tool.called',{id:'c',input:{}}],['tool.failed',{id:'c',error:{message:'stopped'},content:[content('partial')]}],['execution.failed',{}]] as const)
      yield {type:'session.'+name,created:at,data:{sessionID:'s',assistantMessageID:'a',...extra}};
    done();
  }
  const stop=await createPlugin(async event=>{events.push(event);return {sessionId:'s',conversationId:'u',context:'',overview:''};})
    .setup({location:{directory:'/fixture'},session:{async hook(name,cb){hooks.set(name,cb);return {async dispose(){}};}},event:{subscribe:stream}});
  await hooks.get('prompt')!({sessionID:'s',messageID:'u',prompt:'request'}); start(); await finished; await stop();
  const wire=store.uploadTraces(session.id,events.flatMap(e=>e.records??[])).map(r=>r.message!);
  const results=wire.filter(m=>m.role==='tool');
  assert.equal(results.length,1);
  assert.match(String(results[0].content),/stopped/);
  assert.match(String(results[0].content),/partial/);
  assert.equal(results[0].chat_time,new Date(at).toISOString());
});


test('separate manifests keep identical session and message IDs independent across restart and reject physical aliases',async t=>{
  const one=fixture(t,1), two=fixture(t,2);
  const folder=join(one.home,'.memos-project-memory','adapters');
  mkdirSync(folder,{recursive:true});
  const pin=(major:number,database:string)=>writeFileSync(join(folder,'opencode-v'+major+'.json'),JSON.stringify({
    installed:true,database,files:[{path:join(one.home,'v'+major,'plugins','memos-project-memory.ts'),hash:'fixture'}],
  }));
  pin(1,one.source.path);pin(2,two.source.path);
  two.db.prepare('UPDATE session_message SET data=json_set(data,?,?) WHERE id=?').run('$.content[0].text','independent','a');
  for(let i=0;i<2;i++){
    const reader=new HistoryService(one.store,{home:one.home});
    const v1=[...reader['openCodeTurns'](scope(1),one.source,cutoff)];
    const v2=[...reader['openCodeTurns'](scope(2),two.source,cutoff)];
    assert.equal(v1[0].records.at(-1)?.message?.content,'own assistant');
    assert.equal(v2[0].records.at(-1)?.message?.content,'independent');
    assert.deepEqual([...reader['openCodeTurns'](scope(2),one.source,cutoff)],[]);
    assert.deepEqual([...reader['openCodeTurns'](scope(1),two.source,cutoff)],[]);
    reader.close();
  }
  const alias=join(one.home,'alias.db');
  linkSync(one.source.path,alias);pin(2,alias);
  assert.deepEqual(await one.sources(1),[]);
  assert.deepEqual(await one.sources(2),[]);
  assert.deepEqual(one.read(1),[]);
  assert.deepEqual(one.read(2,{...two.source,path:alias}),[]);
  assert.equal(one.store.rows('SELECT * FROM traces').length,0);
});

test('wrong-generation automatic recovery cannot create a session or checkpoint, and independent sources recover once',async t=>{
  const one=fixture(t,1),two=fixture(t,2);
  const folder=join(one.home,'.memos-project-memory','adapters');
  mkdirSync(folder,{recursive:true});
  const pin=(major:number,database:string)=>writeFileSync(join(folder,'opencode-v'+major+'.json'),JSON.stringify({
    installed:true,installedAt:new Date(at-1000).toISOString(),database,
    files:[{path:join(one.home,'config'+major,'plugins/memos-project-memory.ts'),hash:'fixture'}],
  }));
  pin(1,two.source.path);pin(2,one.source.path);
  await one.history.recoverNative();
  for(const table of ['sessions','traces','native_checkpoints']) assert.equal(one.store.rows('SELECT * FROM '+table).length,0);
  pin(1,one.source.path);pin(2,two.source.path);
  two.db.prepare('UPDATE session_message SET data=json_set(data,?,?) WHERE id=?').run('$.content[0].text','independent','a');
  await one.history.recoverNative();
  const restarted = new HistoryService(one.store,{home:one.home});
  await restarted.recoverNative();
  restarted.close();
  const traces=one.store.rows(`SELECT s.agentType, json_extract(t.message,'$.content') AS body, json_extract(t.message,'$.chat_time') AS stamp
    FROM traces t JOIN sessions s ON s.id=t.sessionId ORDER BY s.agentType,t.id`);
  assert.deepEqual(traces.map(r=>[r.agentType,r.body]),[
    ['opencode-v1','own user'],['opencode-v1','own assistant'],['opencode-v2','own user'],['opencode-v2','independent'],
  ]);
  assert.deepEqual(traces.map(r=>r.stamp),[at,at+1,at,at+1].map(n=>new Date(n).toISOString()));
  assert.equal(one.store.rows('SELECT * FROM native_checkpoints').length,2);
  assert.equal(one.store.batches().length,0);
});
