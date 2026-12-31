import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { createLocalServer } from '../../src/server/http.ts';
import { contextScope } from '../../src/server/memory-access.ts';
import { resolveMcpContext } from '../../src/mcp/context.ts';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { accountSpaces, configureAgent, PluginService } from '../helpers/configured-service.ts';
import { history, sources, turns } from '../../src/adapters/claude-cowork/capture.ts';
import { hookSession, projects } from '../../src/adapters/claude-cowork/projects.ts';
import { hook } from '../../src/adapters/claude-cowork/index.ts';
import { profile, events, pluginEnabled } from '../../src/adapters/claude-cowork/profile.ts';
import { deployAdapters, installAdapter, uninstallAdapter } from '../../src/adapters/installer.ts';
import { HistoryService } from '../../src/server/history.ts';
import { captureTurn } from '../../src/storage/turn-capture.ts';
import type { AgentEvent } from '../../src/adapters/types.ts';

async function collect<T>(source: AsyncIterable<T>) {
  const values: T[] = [];
  for await (const value of source) values.push(value);
  return values;
}

function fixture(t: TestContext) {
  const home = realpathSync(mkdtempSync(join(tmpdir(), 'memos-cowork-')));
  const root = join(home, 'repo'), other = join(home, 'other');
  const dir = join(home, 'Library/Application Support/Claude-3p/local-agent-mode-sessions/account/org');
  const sessionId = 'local_aabbccdd-1234-4567-8912-123456789012', cliSessionId = '11111111-2222-3333-4444-555555555555';
  const path = join(dir, 'aabbccdd/.claude/projects/session', cliSessionId + '.jsonl');
  const space = {id:'native-space',name:'Research',folders:[{path:root}]};
  const meta = {sessionId,cliSessionId,spaceId:space.id,userSelectedFolders:[root],cwd:join(dir,'aabbccdd/outputs')};
  const save = (name:string, value:unknown) => writeFileSync(join(dir, name + '.json'), JSON.stringify(value));
  for (const pathName of [dirname(path), root, other]) mkdirSync(pathName,{recursive:true});
  save('spaces',{spaces:[space]});
  save(sessionId,meta);
  const start = Date.now()+1000;
  const rows = [
    {type:'user',promptId:'prompt',message:{role:'user',content:'Remember this'}},
    {type:'assistant',message:{role:'assistant',content:[{type:'tool_use',id:'call',name:'Read',input:{path:'file'}}],stop_reason:'tool_use'}},
    {type:'user',message:{role:'user',content:[{type:'tool_result',tool_use_id:'call',content:'done'}]}},
    {type:'assistant',message:{role:'assistant',content:[{type:'text',text:'Answer'}],stop_reason:'end_turn'}},
  ].map((row,i)=>({...row,sessionId:cliSessionId,entrypoint:'local-agent',cwd:'/private/var/empty',uuid:'message-'+i,timestamp:new Date(start+i).toISOString()}));
  const transcript = (items:unknown[])=>writeFileSync(path,items.map(row=>JSON.stringify(row)).join('\n')+'\n');
  transcript(rows);
  const input = {session_id:cliSessionId,transcript_path:path,prompt_id:'prompt',cwd:'/private/var/empty'};
  const service = new PluginService(join(home,'data'),{home,codexRoots:[]});
  service.configure({apiKey:'fixture-key'});
  t.after(async()=>{await service.stop();rmSync(home,{recursive:true,force:true});});
  return {home,root,other,dir,meta,input,path,space,rows,save,transcript,service};
}

test('Viewer lists catalog projects with and without sessions, preserves names and shares only verified roots',async t=>{
  const {service,home,root,other,space,save}=fixture(t);
  configureAgent(home,profile.id);
  save('spaces',{spaces:[space,{...space,id:'second',name:'Same folder'},
    {id:'empty',name:'No folder',folders:[]},{id:'multi',name:'Two',folders:[{path:root},{path:other}]},
    {id:'gone',name:'Gone',folders:[{path:join(home,'missing')}]},
    {id:'six',name:'Unused',folders:[{path:other}]},{id:'seven',name:'Relative',folders:[{path:'tmp'}]}]});
  service.store.bindProject('Code',root,'S1',service.config.value.baseUrl,'claude-code');
  const list=await service.projects(profile.id,true);
  assert.equal(list.length,7);
  assert.equal(new Set(list.map(p=>p.workspaceKey)).size,7);
  assert.deepEqual(list.filter(p=>p.root===root).map(p=>p.name).sort(),['Research','Same folder']);
  for(const p of list.filter(p=>p.root===root))assert.deepEqual(p.spaceIds,['S1']);
  assert.equal(list.find(p=>p.name==='No folder')?.bindingUnavailable,'no-directory');
  assert.equal(list.find(p=>p.name==='Two')?.bindingUnavailable,'multiple-directories');
  assert.equal(list.find(p=>p.name==='Gone')?.bindingUnavailable,'directory-unavailable');
  assert.equal(list.find(p=>p.name==='Relative')?.bindingUnavailable,'no-directory');
  assert.equal(service.store.memory.resolve(profile.id,other),undefined);
  const scope=service.store.memory.resolve(profile.id,root)!;
  assert.deepEqual(scope.spaceIds,['S1']);
  assert.notEqual(scope.id,service.store.memory.resolve('claude-code',root)!.id);
  assert.equal(service.store.memory.resolve(profile.id,'/private/var/empty'),undefined);
  const selected=list.find(p=>p.name==='Research')!;
  save('spaces',{spaces:[{...space,folders:[{path:other}]}]});
  await assert.rejects(service.bindProject({agentType:profile.id,root,workspaceKey:selected.workspaceKey,spaceId:'S2'}),/verified working directory/);
});

test('only an unambiguous session in its own Desktop account can authorize a folder',async t=>{
  const {home,meta,input,save,other,root,path,space,dir}=fixture(t);
  assert.equal((await hookSession(input,home))?.cwd,root);
  assert.equal(await hookSession({...input,transcript_path:join(other,'fake.jsonl')},home),undefined);
  assert.equal(await hookSession({...input,session_id:'unrelated'},home),undefined);
  for(const spaceId of [undefined,'deleted']) {
    save(meta.sessionId,{...meta,spaceId});
    assert.equal(await hookSession(input,home),undefined);
  }
  save(meta.sessionId,meta);
  save('spaces',{spaces:[{...space,folders:[{path:other}]}]});
  assert.equal(await hookSession(input,home),undefined);
  save('spaces',{spaces:[space,space]});
  assert.deepEqual(await projects(home),[]);
  save('spaces',{spaces:[space]});
  const target=join(dir,'unrelated');
  writeFileSync(target,readFileSync(path));rmSync(path);symlinkSync(target,path);
  assert.equal((await collect(sources(root,home))).length,0);
});

test('native history keeps genuine tool records and host clocks and rejects a reassigned source', async t=>{
  const {home,root,other,service,rows,space,save,transcript,meta,path,dir}=fixture(t);
  const [source]=await collect(sources(root,home));
  const cutoff=new Date(Date.now()+10000).toISOString();
  const [turn]=await collect(history(source!,cutoff,home));
  assert.deepEqual(turn!.records.map(r=>r.message?.role),['user','assistant','tool','assistant']);
  assert.deepEqual(turn!.records.map(r=>r.message?.chat_time),rows.map(r=>r.timestamp));
  const bound=service.store.bindProject('Research',root,'S1',service.config.value.baseUrl,profile.id);
  const reader=new HistoryService(service.store,{home});
  t.after(()=>reader.close());
  const selected=await reader.selectTurns(bound.scopeId,'2000-01-01T00:00:00.000Z',cutoff,5);
  assert.equal(selected.turns.length,1);
  assert.equal(selected.turns[0]!.sessionId,source!.nativeSessionId);
  save('spaces',{spaces:[{...space,folders:[{path:other}]}]});
  assert.equal((await collect(history(source!,cutoff,home))).length,0);
  save('spaces',{spaces:[space]});
  save(meta.sessionId,{...meta,spaceId:'deleted'});
  assert.deepEqual(await collect(history(source!,cutoff,home)),[]);
  save(meta.sessionId,meta);
  assert.deepEqual(await collect(history({...source!,path:join(other,'foreign.jsonl')},cutoff,home)),[]);
  const replacement=join(dir,'replacement.jsonl');
  writeFileSync(replacement,readFileSync(path));rmSync(path);symlinkSync(replacement,path);
  assert.deepEqual(await collect(history(source!,cutoff,home)),[]);
  rmSync(path);
  transcript([rows[0],rows[0],{...rows[3],sessionId:'foreign'},{...rows[3],isApiErrorMessage:true}]);
  const [failed]=await collect(turns(source!));
  assert.equal(failed!.records.length,1);
  assert.equal((await collect(history(source!,cutoff,home))).length,0);
});

test('hooks retrieve project context and replay a completed turn once with the original timestamps',async t=>{
  const {home,root,input,service,meta,rows}=fixture(t);
  const {store}=service;
  configureAgent(home,profile.id);
  store.bindProject('Existing',root,'S1',service.config.value.baseUrl,'claude-code');
  const sent:AgentEvent[]=[];
  const send=async(event:AgentEvent)=>{
    sent.push(event);
    if(event.event!=='session-start')captureTurn(store,event,true);
    return {sessionId:'session',conversationId:'turn',captured:true,context:'project context',overview:'project context'};
  };
  const call=(hook_event_name:string)=>hook({...input,hook_event_name,prompt:'Remember this'},home,send);
  assert.equal((await call('SessionStart'))?.hookSpecificOutput.additionalContext,'project context');
  assert.equal((await call('UserPromptSubmit'))?.hookSpecificOutput.additionalContext,'project context');
  await call('Stop');await call('Stop');await call('SessionEnd');
  assert.deepEqual(sent.slice(-3).map(event=>event.event),['turn-end','turn-end','session-end']);
  assert.ok(sent.every(e=>e.cwd===root && e.nativeSessionId===meta.sessionId && e.agentType===profile.id));
  const traces=store.rows('SELECT message FROM traces ORDER BY rowid');
  assert.deepEqual(traces.map(r=>JSON.parse(String(r.message)).chat_time),rows.map(r=>r.timestamp));
  assert.equal(store.rows('SELECT * FROM turns').length,1);
  const session=store.session(String(store.row('SELECT id FROM sessions')!.id))!;
  assert.deepEqual(store.memory.forSession(session)?.spaceIds,['S1']);
  assert.equal(store.rows('SELECT * FROM projects').length,1);
});

test('Cowork links each MCP call to its Desktop turn even when the initial prompt hook arrived too early', async t => {
  const {home,root,other,service,meta,input,save,space}=fixture(t);
  const {store}=service;
  store.bindProject('Research',root,'S1',service.config.value.baseUrl,profile.id);
  store.bindProject('Other',other,'S2',service.config.value.baseUrl,profile.id);
  accountSpaces(service,'S1','S2');
  const server=createLocalServer(service);
  const previous=process.env.MEMOS_PM_URL;
  t.after(()=>{
    if(previous===undefined)delete process.env.MEMOS_PM_URL;
    else process.env.MEMOS_PM_URL=previous;
    server.close();
  });
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  const address=server.address();
  assert.ok(address && typeof address!=='string');
  process.env.MEMOS_PM_URL='http://127.0.0.1:'+address.port;

  const context=(id:string,session=meta.cliSessionId,env:NodeJS.ProcessEnv={})=>resolveMcpContext(
    {'claudecode/toolUseId':id},profile.id,{HOME:home,CLAUDE_CODE_SESSION_ID:session,...env});
  const tool={...input,hook_event_name:'PreToolUse',tool_name:'mcp__plugin_memos-project-memory_memos__list_topics',tool_use_id:'call'};
  save(meta.sessionId,{...meta,cliSessionId:undefined});
  await hook({...input,hook_event_name:'UserPromptSubmit',prompt:'Remember this'},home);
  save(meta.sessionId,meta);
  await hook({...tool,tool_name:'Read'},home);
  await hook({...tool,agent_id:'child'},home);
  assert.equal(await context('call'),'');
  // Identical call IDs in two concurrent Cowork projects must remain independent.
  const second={sessionId:'local_'+crypto.randomUUID(),cliSessionId:crypto.randomUUID(),spaceId:'other',userSelectedFolders:[other]};
  save('spaces',{spaces:[space,{id:second.spaceId,folders:[{path:other}]}]});
  save(second.sessionId,second);
  await Promise.all([hook(tool,home),hook({...tool,session_id:second.cliSessionId,transcript_path:undefined},home)]);
  const first=await context('call');
  assert.ok(first);
  const owner=await service.mcpContext(first);
  assert.equal(owner?.nativeSessionId,meta.sessionId);
  assert.equal(owner?.nativeTurnId,input.prompt_id);
  assert.deepEqual(contextScope(service,owner!)?.spaceIds,['S1']);
  const sibling=await service.mcpContext(await context('call',second.cliSessionId));
  assert.equal(sibling?.nativeSessionId,second.sessionId);
  assert.deepEqual(contextScope(service,sibling!)?.spaceIds,['S2']);
  assert.equal(await context('call','unknown'),'');
  assert.equal(await context('unregistered'),'');
  await hook({...tool,tool_use_id:'same-prompt'},home);
  assert.equal(await context('same-prompt',meta.cliSessionId,{CODEX_THREAD_ID:'outer',CODEX_TOOL_CALL_ID:'outer-call'}),first);
  assert.equal(store.rows('SELECT * FROM create_contexts').length,2);
  assert.equal(store.rows('SELECT * FROM traces').length,0);

  const next={...tool,prompt_id:'next',tool_use_id:'next-call'};
  await service.createContext({agentType:profile.id,nativeSessionId:meta.sessionId,nativeTurnId:'next',event:'turn-start',cwd:root});
  await hook(next,home);
  assert.equal((await service.mcpContext(await context('next-call')))?.nativeTurnId,'next');
  assert.equal(await context('call'),'');
  await hook({...tool,tool_use_id:'late'},home);
  assert.equal(await context('late'),'');
  await hook({...next,hook_event_name:'SessionEnd'},home);
  assert.equal(await context('next-call'),'');
});

function selectAccount(home: string, user = 'account', org: string | undefined = 'org') {
  const desktop = join(home,'Library/Application Support/Claude-3p');
  writeFileSync(join(desktop,'config.json'), JSON.stringify({lastKnownAccountUuid:user,lastActiveOrgUuid:org}));
  writeFileSync(join(desktop,'claude_desktop_config.json'), JSON.stringify({deploymentMode:'3p'}));
  return desktop;
}

test('deployment automatically registers Cowork for the selected account and leaves other accounts and agents alone',async t=>{
  const {home,dir,save}=fixture(t);
  const desktop=selectAccount(home);
  const sibling=join(dirname(dir),'other-org');
  mkdirSync(sibling);
  const untouched=join(sibling,'cowork_settings.json');
  writeFileSync(untouched,'{"other":true}');
  const code=join(home,'.claude/settings.json');
  mkdirSync(dirname(code),{recursive:true});writeFileSync(code,'{"unchanged":true}');
  const plugins=join(dir,'cowork_plugins');
  const id='memos-project-memory@local-desktop-app-uploads';
  const market=join(plugins,'uploads/local-desktop-app-uploads');
  const root=join(market,'memos-project-memory');
  const ledger=join(plugins,'installed_plugins.json'), settings=join(dir,'cowork_settings.json');
  const catalog=join(market,'.claude-plugin/marketplace.json');
  const read=(path:string)=>JSON.parse(readFileSync(path,'utf8'));
  mkdirSync(dirname(catalog),{recursive:true});
  save('cowork_settings',{lang:'zh',enabledPlugins:{'other@any':false}});
  save('cowork_plugins/installed_plugins',{version:2,plugins:{'other@any':[{scope:'user',installPath:join(plugins,'other')}]}});
  save('cowork_plugins/known_marketplaces',{existing:{source:'elsewhere'}});
  writeFileSync(catalog,JSON.stringify({name:'local-desktop-app-uploads',plugins:[{name:'other'}]}));
  const path=process.env.PATH;
  try {
    if(process.platform==='darwin'){
      writeFileSync(join(home,'plutil'),'#!/bin/sh\ncase "$*" in *"/Applications/Claude.app/"*) echo 20.10192.1 ;; *) exit 1 ;; esac\n',{mode:0o755});
      process.env.PATH=home;
      for(const status of ['updated','unchanged']){
        const result=(await deployAdapters({home})).find(item=>item.id===profile.id);
        assert.equal(result?.status,status,result?.error);
      }
    }else await installAdapter(profile.id,{home});
  } finally {process.env.PATH=path;}
  assert.equal(await pluginEnabled(home),true);
  const initial=readFileSync(ledger,'utf8');
  assert.equal((await installAdapter(profile.id,{home})).pluginEnabled,true);
  assert.equal(readFileSync(ledger,'utf8'),initial);
  assert.equal(read(ledger).plugins[id].length,1);
  assert.equal(read(ledger).plugins[id][0].installPath,root);
  assert.equal(read(ledger).plugins[id][0].scope,'user');
  assert.deepEqual(read(catalog).plugins.map((p:any)=>p.name),['other','memos-project-memory']);
  assert.equal(read(join(plugins,'known_marketplaces.json')).existing.source,'elsewhere');
  assert.equal(read(settings).enabledPlugins[id],true);
  assert.equal(read(settings).enabledPlugins['other@any'],false);
  assert.equal(read(settings).lang,'zh');
  assert.equal(readFileSync(untouched,'utf8'),'{"other":true}');
  assert.equal(readFileSync(code,'utf8'),'{"unchanged":true}');
  for(const file of ['.claude-plugin/plugin.json','hooks/hooks.json','.mcp.json','skills/memos-memory/SKILL.md'])
    assert.deepEqual(readFileSync(join(root,file)),readFileSync(join(home,'.memos-project-memory/plugins/claude-cowork',file)));
  assert.deepEqual(Object.keys(read(join(root,'hooks/hooks.json')).hooks),events);
  assert.equal(read(join(root,'.mcp.json')).mcpServers.memos.args.at(-1),profile.id);
  const disabled=read(settings);disabled.enabledPlugins[id]=false;save('cowork_settings',disabled);
  assert.equal((await installAdapter(profile.id,{home})).pluginEnabled,false);
  assert.equal(read(settings).enabledPlugins[id],false);
  selectAccount(home,'account','other-org');
  assert.equal(await pluginEnabled(home),false);
  assert.equal(readFileSync(untouched,'utf8'),'{"other":true}');
  selectAccount(home);
  await uninstallAdapter(profile.id,{home});
  assert.equal(existsSync(join(root,'.claude-plugin/plugin.json')),false);
  assert.equal(existsSync(join(root,'hooks/hooks.json')),false);
  assert.equal(existsSync(join(root,'skills/memos-memory/SKILL.md')),false);
  assert.deepEqual(read(settings),{lang:'zh',enabledPlugins:{'other@any':false}});
  assert.deepEqual(Object.keys(read(ledger).plugins),['other@any']);
  assert.deepEqual(read(catalog).plugins,[{name:'other'}]);
  assert.equal(readFileSync(code,'utf8'),'{"unchanged":true}');
  assert.equal(existsSync(join(desktop,'org-plugins')),false);
});

test('Cowork repairs an empty registration left by an older reset, without adopting a live plugin',async t=>{
  const {home,dir,save}=fixture(t);
  selectAccount(home);
  const manifest=join(home,'.memos-project-memory/adapters/claude-cowork.json');
  const market=join(dir,'cowork_plugins/uploads/local-desktop-app-uploads');
  const root=join(market,'memos-project-memory');
  const key='memos-project-memory@local-desktop-app-uploads';
  const read=(file:string)=>JSON.parse(readFileSync(file,'utf8'));
  assert.equal((await installAdapter(profile.id,{home})).pluginEnabled,true);
  const forgetInstall=()=>{
    rmSync(manifest);
    rmSync(join(home,'.memos-project-memory/plugins/claude-cowork'),{recursive:true});
  };
  forgetInstall();
  const descriptor=join(root,'.claude-plugin/plugin.json');
  writeFileSync(descriptor,'{"name":"memos-project-memory","description":"manual install"}');
  await installAdapter(profile.id,{home});
  assert.equal(read(manifest).coworkAccount,undefined);
  assert.equal(read(descriptor).description,'manual install');

  // Old reset removed the package and ownership record, leaving Desktop's registry and empty directories.
  for(const file of ['.claude-plugin/plugin.json','hooks/hooks.json','.mcp.json','skills'])
    rmSync(join(root,file),{recursive:true});
  assert.equal(await pluginEnabled(home),false);
  assert.equal((await installAdapter(profile.id,{home})).pluginEnabled,true);
  assert.equal(read(manifest).coworkAccount,dir);
  for(const file of ['.claude-plugin/plugin.json','hooks/hooks.json','.mcp.json','skills/memos-memory/SKILL.md'])
    assert.ok(existsSync(join(root,file)));
  assert.equal(read(join(dir,'cowork_plugins/installed_plugins.json')).plugins[key].length,1);
  assert.equal(read(join(market,'.claude-plugin/marketplace.json')).plugins.length,1);
  save('cowork_settings',{enabledPlugins:{[key]:false}});
  rmSync(root,{recursive:true});forgetInstall();
  assert.equal((await installAdapter(profile.id,{home})).pluginEnabled,false);
  assert.equal(read(manifest).coworkAccount,dir);
  assert.equal(read(join(dir,'cowork_settings.json')).enabledPlugins[key],false);
});

test('Cowork resolves shortened UUIDs without picking another account or guessing between organizations',async t=>{
  const {home,dir}=fixture(t);
  const desktop=selectAccount(home,'aabbccdd-0123-4567-8912-abcdefabcdef','');
  const base=join(desktop,'local-agent-mode-sessions/aabbccdd');
  const target=join(base,'00000000');
  mkdirSync(target,{recursive:true});mkdirSync(join(base,'eeff0011'));
  await installAdapter(profile.id,{home});
  assert.equal(existsSync(join(target,'cowork_settings.json')),false);
  selectAccount(home,'aabbccdd-0123-4567-8912-abcdefabcdef','00000000-0000-0000-0000-000000000000');
  assert.equal((await installAdapter(profile.id,{home})).pluginEnabled,true);
  assert.equal(existsSync(join(dir,'cowork_settings.json')),false);
  assert.equal(existsSync(join(base,'eeff0011/cowork_settings.json')),false);
});

test('Cowork leaves disabled uploads, mandatory scanning and user-removed plugins alone',async t=>{
  const {home,dir,save}=fixture(t);
  const desktop=selectAccount(home);
  const config=join(desktop,'claude_desktop_config.json');
  for(const policy of [{userPluginUploadsEnabled:false},{workspace:{skillScanningEnabled:true}}]){
    writeFileSync(config,JSON.stringify({deploymentMode:'3p',...policy}));
    const result=await installAdapter(profile.id,{home});
    assert.equal(result.pluginEnabled,false);
    assert.equal(existsSync(join(dir,'cowork_plugins')),false);
  }
  selectAccount(home);
  await installAdapter(profile.id,{home});
  save('cowork_plugins/installed_plugins',{version:2,plugins:{}});
  save('cowork_settings',{enabledPlugins:{}});
  assert.equal((await installAdapter(profile.id,{home})).pluginEnabled,false);
  assert.deepEqual(JSON.parse(readFileSync(join(dir,'cowork_plugins/installed_plugins.json'),'utf8')).plugins,{});
});

test('Cowork refuses invalid registries and links, without committing a partial install',async t=>{
  const {home,dir,other}=fixture(t);
  selectAccount(home);
  const ledger=join(dir,'cowork_plugins/installed_plugins.json');
  mkdirSync(dirname(ledger));writeFileSync(ledger,'{broken');
  await assert.rejects(installAdapter(profile.id,{home}),SyntaxError);
  assert.equal(readFileSync(ledger,'utf8'),'{broken');
  assert.equal(existsSync(join(home,profile.configPath!)),false);
  rmSync(ledger);
  symlinkSync(other,join(dir,'cowork_plugins/uploads'),'dir');
  await assert.rejects(installAdapter(profile.id,{home}),/Invalid Cowork installation path/);
  assert.equal(existsSync(join(other,'local-desktop-app-uploads')),false);
  assert.equal(existsSync(join(dir,'cowork_settings.json')),false);
});

test('Cowork activation requires a matching install and an explicit enable in the same account',async t=>{
  const {home,dir,save}=fixture(t);
  const id='memos-project-memory@local-desktop-app-uploads';
  await installAdapter(profile.id,{home});
  assert.equal(await pluginEnabled(home),false);
  selectAccount(home);
  const installPath=join(dir,'cowork_plugins/cache/memos-project-memory');
  const installed={plugins:{[id]:[{scope:'user',installPath}]}};
  mkdirSync(installPath,{recursive:true});
  save('cowork_plugins/installed_plugins',installed);
  assert.equal(await pluginEnabled(home),false);
  const other=join(dirname(dir),'another');
  mkdirSync(other);
  writeFileSync(join(other,'cowork_settings.json'),JSON.stringify({enabledPlugins:{[id]:true}}));
  assert.equal(await pluginEnabled(home),false);
  save('cowork_settings',{enabledPlugins:{[id]:false}});
  assert.equal(await pluginEnabled(home),false);
  save('cowork_settings',{enabledPlugins:{[id]:true}});
  assert.equal(await pluginEnabled(home),false);
  mkdirSync(join(installPath,'hooks'));
  writeFileSync(join(installPath,'hooks/hooks.json'),readFileSync(join(home,profile.configPath!)));
  assert.equal(await pluginEnabled(home),true);
  save('cowork_plugins/installed_plugins',{plugins:{[id]:[]}});
  assert.equal(await pluginEnabled(home),false);
  save('cowork_plugins/installed_plugins',installed);
  writeFileSync(join(dir,'cowork_settings.json'),'{');
  assert.equal(await pluginEnabled(home),false);
});

test('install and uninstall only own a separate Desktop plugin; disabled callbacks are inert',async t=>{
  const {home,input}=fixture(t);
  const settings=join(home,'.claude/settings.json');
  mkdirSync(dirname(settings),{recursive:true});writeFileSync(settings,'{"other":true}');
  await installAdapter(profile.id,{home});
  const file=join(home,profile.configPath!);
  const config=JSON.parse(readFileSync(file,'utf8'));
  assert.deepEqual(Object.keys(config.hooks),events);
  assert.match('mcp__plugin_memos-project-memory_memos__list_topics',new RegExp(config.hooks.PreToolUse[0].matcher));
  assert.doesNotMatch('Read',new RegExp(config.hooks.PreToolUse[0].matcher));
  for(const event of events) assert.match(config.hooks[event][0].hooks[0].command,/claude-cowork\/index\.(ts|js)/);
  await installAdapter(profile.id,{home});
  assert.equal(JSON.parse(readFileSync(file,'utf8')).hooks.Stop.length,1);
  await uninstallAdapter(profile.id,{home});
  assert.equal(readFileSync(settings,'utf8'),'{"other":true}');
  assert.equal(existsSync(join(home,'.memos-project-memory/plugins/claude-cowork/.claude-plugin/plugin.json')),false);
  assert.equal(await hook({...input,hook_event_name:'SessionStart'},home,async()=>{throw Error('unexpected call');}),undefined);
});

test('recovery finds completed turns without a live hook and honors the installation window',async t=>{
  const {home,service,root,meta,transcript,rows}=fixture(t);
  const {store}=service;
  configureAgent(home,profile.id);
  const since=Date.now()-10000;
  writeFileSync(join(home,'.memos-project-memory/adapters',profile.id+'.json'),JSON.stringify({installedAt:new Date(since).toISOString()}));
  const prior=rows.map((r,i)=>({...r,uuid:'before-'+i,promptId:i===0?'before':undefined,timestamp:new Date(since-1000+i).toISOString()}));
  const after=rows.map((r,i)=>({...r,timestamp:new Date(since+1000+i).toISOString()}));
  transcript([...prior,...after]);
  const reader=new HistoryService(store,{home});
  t.after(()=>reader.close());
  await reader.recoverNative(true);
  await reader.recoverNative(true);
  const stored=store.rows('SELECT message FROM traces ORDER BY rowid');
  assert.deepEqual(stored.map(r=>JSON.parse(String(r.message)).chat_time),after.map(r=>r.timestamp));
  assert.equal(store.row('SELECT nativeSessionId FROM sessions')?.nativeSessionId,meta.sessionId);
  assert.equal(store.row('SELECT cwd FROM sessions')?.cwd,root);
  assert.equal(store.rows('SELECT * FROM bindings').length,0);
});

test('a late Desktop write is recovered once after Stop and SessionEnd without replaying the previous prompt',async t=>{
  const {home,service,input,rows,transcript}=fixture(t);
  await installAdapter(profile.id,{home});
  const sent:AgentEvent[]=[];
  const send=async(event:AgentEvent)=>{
    sent.push(event);
    return service.event(event);
  };
  const reader=new HistoryService(service.store,{home});
  t.after(()=>reader.close());
  const previous=rows.map((row,i)=>({...row,uuid:'previous-'+i,promptId:'previous',timestamp:new Date(i).toISOString()}));
  const current=rows.map((row,i)=>({...row,timestamp:new Date(Date.now()).toISOString(),uuid:'current-'+i}));
  transcript(previous);
  const call=(hook_event_name:string)=>hook({...input,hook_event_name,prompt:'Remember this'},home,send);
  await call('UserPromptSubmit');
  await call('Stop');
  transcript([...previous,...current.slice(0,3)]);
  await call('Stop');
  await call('SessionEnd');
  assert.deepEqual(sent.map(event=>event.event),['turn-start','session-end']);
  await reader.recoverNative(true);
  assert.equal(service.store.rows('SELECT * FROM traces').length,0);
  transcript([...previous,...current]);
  await reader.recoverNative(true);
  await reader.recoverNative(true);
  const traces=service.store.rows('SELECT message FROM traces ORDER BY rowid');
  assert.deepEqual(traces.map(r=>JSON.parse(String(r.message)).chat_time),current.map(r=>r.timestamp));
  assert.equal(service.store.rows('SELECT * FROM turns').length,1);
});

test('a verified prompt goes through the service and returns only the shared directory recall',async t=>{
  const {service,home,root,input,meta}=fixture(t);
  configureAgent(home,profile.id);
  accountSpaces(service,'S1');
  service.store.bindProject('Existing',root,'S1',service.config.value.baseUrl,'claude-code');
  const queries:unknown[]=[];
  service.cloud.call=async(endpoint,body,identity)=>{
    assert.equal(endpoint,'search/memory');
    assert.equal(identity!.agentType,profile.id);
    const query=body as {query:string;space_ids:string[]};
    queries.push([query.query,query.space_ids]);
    return {content:'Recall from S1'} as any;
  };
  const prompt={...input,hook_event_name:'UserPromptSubmit',prompt:'Remember this'};
  const send=(event:AgentEvent)=>service.event(event);
  const result=await hook(prompt,home,send);
  assert.deepEqual(result?.hookSpecificOutput,{hookEventName:'UserPromptSubmit',additionalContext:'Recall from S1'});
  assert.deepEqual(queries,[['Remember this',['S1']]]);
  await hook({...input,hook_event_name:'Stop'},home,send);
  assert.equal(service.store.row('SELECT nativeSessionId FROM sessions')?.nativeSessionId,meta.sessionId);
  assert.equal(service.store.rows('SELECT * FROM traces').length,4);
  assert.equal(await hook({...prompt,session_id:'unknown'},home,send),undefined);
  assert.equal(queries.length,1);
});
