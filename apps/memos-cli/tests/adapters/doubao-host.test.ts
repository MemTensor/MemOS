import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, appendFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DoubaoHost } from '../../src/adapters/doubao-work/host.ts';

import { logName, ack, metadata, lifecycle, line } from '../helpers/doubao-log.ts';

async function setup(t: TestContext) {
  const home = await mkdtemp(join(tmpdir(), 'memos-doubao-metadata-'));
  const dir = join(home,'Library/Application Support/DoubaoWork/sdk_storage/log'); await mkdir(dir,{recursive:true});
  const path = join(dir,logName()),host = new DoubaoHost(home);
  t.after(async () => {host.close();await rm(home,{recursive:true,force:true});});
  return {home,dir,path,host};
}
test('never commit partial log lines; rotations, replay and restart preserve terminal identity',async t=>{
  const {home,path,dir,host}=await setup(t);
  await writeFile(path,ack('100','201',1)+metadata('100','/projects/explicit','301',100)+lifecycle('100','201','301'));
  const next = join(dir,logName(Date.now(), 1)), end=lifecycle('100','201','301',true);
  await writeFile(next,end.trimEnd());await host.refresh();assert.equal(host.completed().length,0);
  await appendFile(next,'\n'+end);await host.refresh();assert.equal(host.completed().length,1);
  const reopened=new DoubaoHost(home);try {await reopened.refresh();assert.deepEqual(reopened.completed(),host.completed());} finally {reopened.close();}
});
test('conflicting workspace, duplicate ACK index, failed end and missing native evidence fail closed',async t=>{
  const {path,host}=await setup(t);
  await writeFile(path,ack('100','201',1)+metadata('100','/project','301',100)+lifecycle('100','201','301'));
  await host.refresh();assert.ok(host.active('100','301'));
  await appendFile(path,ack('100','202',1));await host.refresh();assert.equal(host.active('100','301'),undefined);
  await appendFile(path,lifecycle('100','201','301',true,{cancel_source:'user'})+metadata('100','/other','301',100)+lifecycle('100','201','301',true));await host.refresh();
  assert.deepEqual(host.completed(),[]);
});

test('2.38.25 verifies local CLI identity using query_send_timestamp without running_messages', async t => {
  const {home,path:log,host} = await setup(t), start = Date.now()-3000;
  await writeFile(log,workspace('100',home)+ack('100','201',1)+lifecycle('100','201','301',false,{query_send_timestamp:start}));
  await host.refresh();
  assert.equal(host.active('100','301')?.startedAt,start);
  assert.equal(host.active('100','201'),undefined);
  await appendFile(log,lifecycle('100','201','301',true,{query_send_timestamp:start}));
  await host.refresh();
  assert.equal(host.active('100','301'),undefined);
  assert.equal(host.completed()[0]?.questionId,'201');
  await appendFile(log,lifecycle('100','201','301',false,{query_send_timestamp:start+1}));
  await host.refresh();
  assert.deepEqual(host.completed(),[]);
});

function workspace(sid: string, root: string) {
  return line({type:'event',eventName:'general_agent_task_param_workspace_changed',meta:{chatId:sid,resWorkspace:root}});
}
