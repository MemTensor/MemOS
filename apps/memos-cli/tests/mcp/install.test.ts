import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile,mkdtemp,mkdir,rm,writeFile } from 'node:fs/promises';
import { stripTypeScriptTypes } from 'node:module';
import { join } from 'node:path';
import { prepareMcpInstallation,USE_MCP } from '../../src/mcp/install.ts';
import { mcpTools } from '../../src/mcp/tools.ts';
import { installAdapter,uninstallAdapter } from '../../src/adapters/installer.ts';
import { profiles } from '../../src/adapters/registry.ts';
import type { InstallPlan } from '../../src/adapters/_shared/install-files.ts';
function plan(id:string):InstallPlan{return{id,path:'unused',manifest:{},previous:{},configs:[],writes:[],instructions:[]};}
function options(home:string){return{home,executable:process.execPath,entry:'/shared/mcp/server.ts',path:(path:string)=>join(home,path)};}

test('MCP installation targets each Agent’s own configuration, never the Codex file for another Agent',async t=>{
 assert.equal(USE_MCP,true);
 const root=await mkdtemp('/tmp/memos-all-install-');t.after(()=>rm(root,{recursive:true,force:true}));
 for(const profile of profiles.filter(profile=>profile.id!=='doubao-work')){
  const home=join(root,profile.id),p=plan(profile.id);
  await prepareMcpInstallation(p,options(home));
  assert.equal((p.manifest!.mcp as any).status,'configured',profile.id);
  assert.ok(p.configs.length,profile.id);
  assert.ok(p.configs.every(file=>file.path.startsWith(home+'/')));
  if(profile.id!=='codex-cli')assert.ok(p.configs.every(file=>!file.path.includes('/.codex/')),profile.id);
  assert.ok(p.configs.some(file=>file.text.includes(profile.id)),profile.id);
 }
});
test('Doubao skips MCP installation even when an old manifest has connector metadata',async()=>{
 const p=plan('doubao-work');
 p.previous.mcpConfig={path:'legacy'};
 await prepareMcpInstallation(p,options('/tmp/not-written'));
 assert.equal(p.configs.length,0);
 assert.deepEqual(p.manifest,{});
});
test('Grok rejects existing quoted, dotted and inline TOML registrations before writing',async t=>{
 const home=await mkdtemp('/tmp/memos-grok-mcp-');t.after(()=>rm(home,{recursive:true,force:true}));
 const path=join(home,'.grok/config.toml');await mkdir(join(home,'.grok'));
 for(const content of ['[mcp_servers.memos]\ncommand="user"\n','["mcp_servers" . "memos"]\ncommand="user"\n','mcp_servers.memos={command="user"}\n','mcp_servers={other={command="user"}}\n']){
  await writeFile(path,content);const p=plan('grok-build');
  await assert.rejects(prepareMcpInstallation(p,options(home)),/MCP/);assert.equal(p.configs.length,0);assert.equal(await readFile(path,'utf8'),content);
 }
});
test('Qwen Office follows every supported account Skill root and DSH retains its recorded directory',async t=>{
 const home=await mkdtemp('/tmp/memos-account-mcp-');t.after(()=>rm(home,{recursive:true,force:true}));
 for(const relative of ['skills','identities/'+ 'a'.repeat(64)+'/skills','identity-data/v1/'+ 'a'.repeat(64)+'/skills','v2/2/identities/'+ 'a'.repeat(16)+'/skills']){
  const directory=join(home,'.qwenworkcn',relative),p=plan('qwenwork-cn');
  p.manifest!.skillFiles=[{path:join(directory,'memos-memory/SKILL.md'),hash:'fixture'}];
  await prepareMcpInstallation(p,options(home));assert.equal((p.manifest!.mcpConfig as any).path,join(directory,'../mcp.json'));
 }
 const p=plan('deepseek-harness');p.manifest!.dshConfig={path:join(home,'original-dsh/cordis.patch.yml')};
 await prepareMcpInstallation(p,{...options(home),dshHome:join(home,'different-dsh')});assert.equal(p.configs[0]!.path,join(home,'original-dsh/cordis.patch.yml'));
});
test('each Agent installs CLI Skills without MCP instructions and retains its own MCP configuration',async t=>{
 const mcpGuidance=new RegExp('\\bMCP\\b|'+mcpTools.map(tool=>tool.name).join('|'),'i');
 const root=await mkdtemp('/tmp/memos-complete-install-');t.after(()=>rm(root,{recursive:true,force:true}));
 const original=process.env.PATH;
 t.after(()=>{process.env.PATH=original;});
 await writeFile(join(root,'agent'),"#!/bin/sh\necho 2026.12.03-abcdef0\n",{mode:0o755});
 await writeFile(join(root,'kimi'),"#!/bin/sh\necho 2.8.1\n",{mode:0o755});
 await writeFile(join(root,'opencode'),'#!/bin/sh\necho 1.19.6\n',{mode:0o755});
 await writeFile(join(root,'opencode-v2'),'#!/bin/sh\necho 2.3.2\n',{mode:0o755});
 await writeFile(join(root,'workbuddy'),"#!/bin/sh\necho 5.13.1\n",{mode:0o755});
 process.env.PATH=root;
 for(const profile of profiles){
  const home=join(root,'homes',profile.id);
  const skillDirectory=profile.id==='qwenwork-cn'?join(home,'.qwenworkcn/identities','a'.repeat(64),'skills'):undefined;
  const result=await installAdapter(profile.id,{home,cwd:home,...(skillDirectory?{skillDirectory}:{})});
  const docs=result.files.filter(path=>path.endsWith('.md'));
  assert.equal(docs.filter(path=>path.endsWith('/SKILL.md')).length,4,profile.id);
  assert.equal(docs.filter(path=>path.includes('/references/')).length,13,profile.id);
  for(const path of docs){
   const text=await readFile(path,'utf8');
   assert.doesNotMatch(text,mcpGuidance,profile.id+' '+path);
   if(path.endsWith('/SKILL.md')){
    assert.match(text,/standalone shell command without chaining/,profile.id+' '+path);
    assert.doesNotMatch(text,/In Kimi Code,|retry once|retry hint/i,profile.id+' '+path);
   }
   if(path.endsWith('/memos-memory/SKILL.md')){
    for(const example of ['memos search','memos add','--attach','data.deliveries'])assert.ok(text.includes(example),profile.id+' '+example);
   }
  }
  const record=JSON.parse(await readFile(join(home,'.memos-project-memory/adapters',profile.id+'.json'),'utf8'));
  if(profile.id==='doubao-work'){
   assert.equal(result.mcp,undefined);
   assert.equal(record.mcpConfig,undefined);
   assert.equal(record.mcp,undefined);continue;
  }
  assert.equal((result.mcp as any).status,'configured',profile.id);
  const config=record.mcpConfig??record.codexConfig;
  assert.ok(config.path.startsWith(home+'/'),profile.id);
  if(record.mcpConfig)assert.equal(record.mcpConfig.agentType,profile.id);
  if(skillDirectory)assert.equal(config.path,join(skillDirectory,'../mcp.json'));
  assert.ok((await readFile(config.path,'utf8')).includes(profile.id),profile.id);
 }
});
test('OpenCode retains the active JSONC file and refuses foreign or modified ownership',async t=>{
 const home=await mkdtemp('/tmp/memos-jsonc-owner-');t.after(()=>rm(home,{recursive:true,force:true}));
 const oldPath=process.env.PATH;process.env.PATH=home;t.after(()=>{process.env.PATH=oldPath;});
 await writeFile(join(home,'opencode'),'#!/bin/sh\necho 1.19.6\n',{mode:0o755});
 const directory=join(home,'.config/opencode');await mkdir(directory,{recursive:true});
 const path=join(directory,'opencode.jsonc');const original='{\n// keep user settings\n"mcp":{"other":{"command":["user"]},},\n}';await writeFile(path,original);
 await installAdapter('opencode-v1',{home,cwd:home});
 const installed=await readFile(path,'utf8');assert.ok(installed.includes('// keep user settings'));assert.ok(installed.includes('"user"'));
 await installAdapter('opencode-v1',{home,cwd:home});assert.equal(await readFile(path,'utf8'),installed);
 const record=JSON.parse(await readFile(join(home,'.memos-project-memory/adapters/opencode-v1.json'),'utf8'));
 const p=plan('opencode-v1');p.previous.mcpConfig={...record.mcpConfig,agentType:'kilo-cli'};
 await assert.rejects(prepareMcpInstallation(p,options(home)),/another Agent/);assert.equal(p.configs.length,0);
 const modified=installed.replace('"enabled": false','"enabled": true');await writeFile(path,modified);
 await assert.rejects(installAdapter('opencode-v1',{home,cwd:home}),/modified/);assert.equal(await readFile(path,'utf8'),modified);
 await assert.rejects(uninstallAdapter('opencode-v1',{home,cwd:home}),/modified/);assert.equal(await readFile(path,'utf8'),modified);
 await writeFile(path,installed);await uninstallAdapter('opencode-v1',{home,cwd:home});
 assert.ok((await readFile(path,'utf8')).includes('// keep user settings'));assert.doesNotMatch(await readFile(path,'utf8'),/"memos"/);
});
test('hook and extension install/update/uninstall preserve each other’s independent MCP configuration',async t=>{
 const home=await mkdtemp('/tmp/memos-host-ownership-');t.after(()=>rm(home,{recursive:true,force:true}));
 const ids=['claude-code','qwen-code','cline-cli','deepseek-harness'];
 const configs=new Map<string,{path:string;text:string}>();
 for(const id of ids){
  await installAdapter(id,{home,cwd:home});
  const record=JSON.parse(await readFile(join(home,'.memos-project-memory/adapters',id+'.json'),'utf8'));
  const path=record.mcpConfig.path;configs.set(id,{path,text:await readFile(path,'utf8')});
 }
 await uninstallAdapter('qwen-code',{home,cwd:home});
 for(const id of ids.filter(id=>id!=='qwen-code')){const saved=configs.get(id)!;assert.equal(await readFile(saved.path,'utf8'),saved.text,id);}
 await uninstallAdapter('deepseek-harness',{home,cwd:home});
 assert.doesNotMatch(await readFile(configs.get('deepseek-harness')!.path,'utf8'),/memos-mcp|memos-project-memory/);
});
test('DSH migrates its owned generic MCP client to the identity-aware standard bridge',async t=>{
 const home=await mkdtemp('/tmp/memos-dsh-mcp-migration-');t.after(()=>rm(home,{recursive:true,force:true}));
 await installAdapter('deepseek-harness',{home,cwd:home});
 const path=join(home,'.memos-project-memory/adapters/deepseek-harness.json');const record=JSON.parse(await readFile(path,'utf8'));
 const current=record.mcpConfig.block;
 const previous=current.replace(/name: [^\n]+/,"name: '@deepseek-ai/dsh-mcp-client'").replace('      config:\n','      config:\n        serverName: memos\n        transport: stdio\n');
 await writeFile(record.mcpConfig.path,(await readFile(record.mcpConfig.path,'utf8')).replace(current,previous));
 record.mcpConfig.block=previous;await writeFile(path,JSON.stringify(record));
 await installAdapter('deepseek-harness',{home,cwd:home});
 const after=await readFile(record.mcpConfig.path,'utf8');assert.doesNotMatch(after,/@deepseek-ai\/dsh-mcp-client/);
 assert.match(after,/adapters\/deepseek-harness\/mcp\.ts/);assert.ok(after.includes(record.dshConfig.block));
 assert.equal((after.match(/id: memos-mcp/g)??[]).length,1);
});
test('false policy preserves both existing configuration and installation ownership',async t=>{
 const home=await mkdtemp('/tmp/memos-disabled-policy-');t.after(()=>rm(home,{recursive:true,force:true}));
 const source=await readFile(new URL('../../src/mcp/install.ts',import.meta.url),'utf8');
 let code=stripTypeScriptTypes(source.replace('USE_MCP = true','USE_MCP = false'));
 code=code.replace(/from '([^']+)'/g,(_all,path)=>'from '+JSON.stringify(new URL(path,new URL('../../src/mcp/install.ts',import.meta.url)).href));
 const disabled=await import('data:text/javascript;base64,'+Buffer.from(code).toString('base64'));
 const path=join(home,'old.json'),original='{"mcpServers":{"memos":{"command":"original"}}}';await writeFile(path,original);
 const p=plan('claude-code');p.previous.mcpConfig={agentType:p.id,path,format:'json',keys:['mcpServers','memos'],entry:{command:'original'}};
 await disabled.prepareMcpInstallation(p,options(home));assert.equal(p.configs.length,0);assert.deepEqual(p.manifest!.mcpConfig,p.previous.mcpConfig);assert.equal(await readFile(path,'utf8'),original);
});
