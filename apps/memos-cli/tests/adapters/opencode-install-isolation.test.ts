import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, readFile, rm, writeFile, symlink } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { installAdapter, listAgents, uninstallAdapter, deployAdapters } from '../../src/adapters/installer.ts';
import { pathToFileURL } from 'node:url';
import { openCodeDatabasePath, ownsOpenCodeRuntime } from '../../src/adapters/opencode/paths.ts';

for(const first of ['opencode-v1','opencode-v2']){
 test('install, restart and remove independently starting with '+first,async t=>{
  const home=await mkdtemp(join(tmpdir(),'opencode-install-'));
  const options={home,cwd:home},second=first==='opencode-v1'?'opencode-v2':'opencode-v1';
  const old={...process.env};
  t.after(async()=>{
   for(const key of ['PATH','HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','OPENCODE_DB']){
    if(old[key]===undefined)delete process.env[key];else process.env[key]=old[key];
   }
   await rm(home,{recursive:true,force:true});
  });
  const bin=join(home,'bin');await mkdir(bin);
  process.env.PATH=bin;process.env.HOME=home;
  delete process.env.OPENCODE_DB;
  const setup=(id:string)=>{
   process.env.XDG_DATA_HOME=join(home,id,'data');
   process.env.XDG_CONFIG_HOME=join(home,id,'config');
  };
  const read=(id:string)=>readFile(join(home,'.memos-project-memory','adapters',id+'.json'),'utf8');
  const config=(id:string)=>join(home,id,'config/opencode');
  const db=(id:string)=>join(home,id,'data/opencode/opencode.db');
  await writeFile(join(bin,'opencode'),'#!/bin/sh\necho 1.19.6\n',{mode:0o755});
  setup(first);
  await assert.rejects(installAdapter('opencode-v2',options),/OpenCode/);
  await writeFile(join(bin,'opencode-v2'),'#!/bin/sh\necho 2.3.2\n',{mode:0o755});
  const rows=(await listAgents(options)).filter(r=>r.id.startsWith('opencode-'));
  assert.deepEqual(rows.map(r=>r.version),['1.19.6','2.3.2']);
  await installAdapter(first,options);
  const wrapper=pathToFileURL(join(config(first),'plugins/memos-project-memory.ts')).href;
  assert.equal(ownsOpenCodeRuntime(first,wrapper),true);
  assert.equal(ownsOpenCodeRuntime(second,wrapper),false);
  const before=await read(first);
  await assert.rejects(installAdapter(second,options),/other OpenCode/);
  setup(second);
  assert.equal(ownsOpenCodeRuntime(first,wrapper),false);
  process.env.OPENCODE_DB=db(first);
  await assert.rejects(installAdapter(second,options),/other OpenCode/);
  delete process.env.OPENCODE_DB;
  await mkdir(join(home,'alias'));
  await symlink(config(first),join(home,'alias/opencode'));
  process.env.XDG_CONFIG_HOME=join(home,'alias');
  await assert.rejects(installAdapter(second,options),/other OpenCode/);
  setup(second);
  await installAdapter(second,options);
  assert.equal(await read(first),before);
  const other=await read(second);
  const mcp=join(config(second),'opencode.json');
  const mcpText=await readFile(mcp,'utf8');
  assert.match(mcpText,/memos/);
  delete process.env.XDG_CONFIG_HOME;delete process.env.XDG_DATA_HOME;
  for(const id of [first,second]){
   assert.equal(openCodeDatabasePath(id,options),db(id));
   assert.equal(JSON.parse(await read(id)).database,db(id));
   const script=await readFile(join(config(id),'plugins/memos-project-memory.ts'),'utf8');
   assert.ok(script.includes(id));
  }
  const results=(await deployAdapters(options)).filter(r=>r.id.startsWith('opencode-'));
  assert.deepEqual(results.map(r=>r.status),['unchanged','unchanged']);
  await uninstallAdapter(first,options);
  assert.equal(await read(second),other);
  assert.equal(await readFile(mcp,'utf8'),mcpText);
  assert.equal(openCodeDatabasePath(second,options),db(second));
 });
}
