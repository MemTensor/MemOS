import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,mkdir,writeFile,rm} from 'node:fs/promises';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {PluginService} from '../helpers/configured-service.ts';
import { uploadTokens } from '../../src/cloud/upload-capacity.ts';
import { captureUploads } from '../helpers/capture-uploads.ts';

test('historical sessions are materialized oldest first, one capacity batch at a time, with durable receipts',async t=>{
 t.mock.timers.enable({apis:['Date'],now:Date.now()});
 const dir=await mkdtemp(join(tmpdir(),'pm-history-batches-')),sources=join(dir,'sources');await mkdir(sources);
 const row=(type:string,payload:object,time:string)=>JSON.stringify({type,payload,timestamp:time})+'\n';
 for(const [file,id,date] of [['rollout-a-new.jsonl','new','2021-01-01'],['rollout-z-old.jsonl','old','2020-01-01']]) {
  let body=row('session_meta',{id,cwd:'/project',source:'cli'},date+'T00:00:00Z')+row('event_msg',{type:'task_started',turn_id:'turn-'+id},date+'T00:00:01Z');
  body+=row('response_item',{type:'message',id:'user-'+id,role:'user',content:id+'甲'.repeat(100)},date+'T00:00:02Z');
  if(id==='old')body+=row('response_item',{type:'message',id:'huge',role:'assistant',content:'大'.repeat(1000)},date+'T00:00:03Z');
  body+=row('response_item',{type:'message',id:'answer-'+id,role:'assistant',content:id+'乙'.repeat(100),phase:'final_answer'},date+'T00:00:04Z')+row('event_msg',{type:'task_complete',turn_id:'turn-'+id},date+'T00:00:05Z');
  await writeFile(join(sources,file),body);
 }
 const data=join(dir,'data');let service=new PluginService(data,{home:dir,codexRoots:[sources]});
 t.after(async()=>{service.close();await rm(dir,{recursive:true,force:true});});
 service.configure({apiKey:'fixture-key',uploadMaxTokens:800});
 const project=service.store.bindProject('Project','/project','A',service.config.value.baseUrl,'codex-cli');
 await service.history.scan(project.scopeId);
 assert.equal(service.history.catalog(project.scopeId).length,5,JSON.stringify(service.history.status(project.scopeId)));
 assert.equal(service.store.rows('SELECT id FROM traces').length,0);
 let pauseAfterFirst = true;
 const imported: string[][] = [];
 const { call, uploads } = captureUploads();
 const send: typeof call = async <T>(endpoint: string, body: unknown) => {
   if (endpoint === 'add/message') {
     if (pauseAfterFirst) { pauseAfterFirst=false;service.configure({paused:true}); }
     const sessions = service.store.rows('SELECT nativeSessionId FROM sessions ORDER BY nativeSessionId');
     imported.push(sessions.map(row => String(row.nativeSessionId)));
   }
   return call<T>(endpoint, body);
 };
 service.cloud.call=send;
 await service.uploadHistory(project.scopeId);
 assert.equal(uploads.length,1);assert.deepEqual(imported,[['old']]);
 assert.equal(service.config.value.paused,true);
 assert.ok(service.bindingState().find(row=>row.id===project.scopeId)!.history.pending>0);
 service.store.bind(project.scopeId,'B',service.config.value.baseUrl);
 service.configure({paused:true});await service.sync();assert.equal(uploads.length,1);
 service.configure({paused:false});
 await service.sync();
 assert.equal(uploads.length,4);assert.ok(uploads.every(body=>uploadTokens(body.messages)<=800));
 assert.deepEqual(uploads.map(body=>String(body.messages[0]!.content).slice(0,3)),['old','大大大','大大大','new']);
 assert.deepEqual(imported,[['old'],['old'],['old'],['new','old']]);
 assert.ok(uploads.every(body=>body.space_ids[0]==='A'));
 assert.equal(service.store.rows('SELECT id FROM traces').length,5);
 assert.equal(service.deliveries.historyError(project.scopeId),undefined);
 assert.equal(service.bindingState().find(row=>row.id===project.scopeId)!.history.uploading,false);
 await service.uploadHistory(project.scopeId);assert.equal(uploads.length,8);
 assert.equal(service.deliveries.historyPending(project.scopeId,service.history.catalog(project.scopeId)),0);
 const frozen=service.store.rows("SELECT id,messages,attempts,status FROM batches WHERE uploaded=1 ORDER BY id");
 service.close();service=new PluginService(data,{home:dir,codexRoots:[sources]});service.cloud.call=send;
 await service.history.scan(project.scopeId);await service.uploadHistory(project.scopeId);
 assert.equal(uploads.length,8);assert.deepEqual(service.store.rows("SELECT id,messages,attempts,status FROM batches WHERE uploaded=1 ORDER BY id"),frozen);
});
