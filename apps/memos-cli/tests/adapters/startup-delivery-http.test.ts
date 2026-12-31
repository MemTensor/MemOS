import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { accountSpaces, PluginService } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';

test('HTTP overview delivery accepts pure opening identity and existing task session ID',async t=>{
 const home=await mkdtemp(join(tmpdir(),'pm-startup-delivery-'));
 const service=new PluginService(join(home,'data'),{home,codexRoots:[]});
 const server=createLocalServer(service);
 t.after(async()=>{await new Promise<void>(resolve=>server.close(()=>resolve()));await service.stop();await rm(home,{recursive:true,force:true});});
 service.configure({apiKey:'fixture-key'}); accountSpaces(service, 'space');
 service.store.bindProject('Project','/fixture/project','space',service.config.value.baseUrl,'qwen-code');
 service.cloud.call=async endpoint=>{
  assert.equal(endpoint,'get/memory');
  return {topic_detail_list:[{id:'topic',topic_summary:'STARTUP_OVERVIEW'}]} as any;
 };
 await new Promise<void>(resolve=>server.listen(0,'127.0.0.1',resolve));
 const address=server.address();assert.ok(address&&typeof address!=='string');
 const post=async(path:string,body:unknown)=>{
  const response=await fetch(`http://127.0.0.1:${address.port}${path}`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  assert.equal(response.status,200);
  return response.json() as Promise<any>;
 };
 const identity={agentType:'qwen-code',nativeSessionId:'native',cwd:'/fixture/project'};
 const opening=await post('/api/events',{...identity,event:'session-start'});
 assert.equal(opening.sessionId,'');assert.match(opening.overview,/STARTUP_OVERVIEW/);
 assert.equal(service.store.hostContextDelivered(identity.agentType,identity.nativeSessionId),false);
 assert.deepEqual(await post('/api/context-delivery',{sessionId:'',agentType:identity.agentType,nativeSessionId:identity.nativeSessionId}),{ok:true});
 assert.equal(service.store.hostContextDelivered(identity.agentType,identity.nativeSessionId),true);
 assert.equal(service.store.row('SELECT count(*) AS count FROM sessions')!.count,0,'pure opening acknowledgement creates no task session');
 const turn=await post('/api/events',{...identity,event:'turn-start',turnKey:'user-1'});
 assert.ok(turn.sessionId);
 assert.equal(service.store.session(turn.sessionId)!.overviewDelivered,1,'first real turn inherits host delivery');
 service.store.db.prepare('UPDATE sessions SET overviewDelivered=0 WHERE id=?').run(turn.sessionId);
 service.store.db.prepare('UPDATE create_hosts SET overviewDelivered=0 WHERE agentType=? AND nativeSessionId=?').run(identity.agentType,identity.nativeSessionId);
 assert.deepEqual(await post('/api/context-delivery',{sessionId:turn.sessionId}),{ok:true});
 assert.equal(service.store.session(turn.sessionId)!.overviewDelivered,1);
 assert.equal(service.store.hostContextDelivered(identity.agentType,identity.nativeSessionId),true);
});
