import { openCodeHosts } from './opencode/hosts.ts';
import { packageModule, resourceRoot } from '../runtime/paths.ts';
import { prepareMcpRemoval } from '../mcp/config.ts';
import { prepareMcpInstallation, McpConfigurationUnavailable } from '../mcp/install.ts';
import { adapterConfigured, manifestPath, captureInstallation } from './_shared/installation.ts';
import { access, mkdir, readFile, readdir, writeFile, rm, realpath, open } from 'node:fs/promises';
import { homedir } from 'node:os';
import { dirname, join, delimiter } from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { warn } from '../runtime/deploy-log.ts';
import { checkGrokRoute, grokHome, grokWarnings, moveGrokHooks } from './grok-build/install.ts';
import { cursorCutoverDate } from './cursor-cli/profile.ts';
import { profiles, getProfile, defaultAdapterIds, integrations, hookEvents } from './registry.ts';
import { skillBundle } from './_shared/skill-bundle.ts';
import { submitHookTimeoutSeconds } from './_shared/deadline.ts';
import { object } from './_shared/transcript.ts';
import { qwenworkSkills } from './qwenwork-cn/paths.ts';
import type { AdapterProfile } from './types.ts';
import { type DshConfig } from './deepseek-harness/config.ts';
import { removeCodexMcp, type CodexMcpConfig } from './codex-cli/config.ts';
import { commitInstallPlans, digest, installPath, readText, recordedPaths, skillRoot, unsharedFiles, type InstallPlan } from './_shared/install-files.ts';
export { adapterConfigured };
const run=promisify(execFile);
const marker='memos-project-memory';
const antigravityGroup=(id:string)=>id==='antigravity-app'?marker+'-app':marker;
interface Options { home?:string; cwd?:string; dshHome?:string; skillDirectory?:string; codexShellOnly?:boolean }
interface Manifest { configPath?:string; entries?:Record<string,unknown>; skillFile:string; skillHash:string; skillFiles?:Array<{path:string;hash:string}>; previousEnabled?:unknown; codexShellOnly?:boolean; codexConfig?:CodexMcpConfig }
export interface InstallResult { installed:boolean; pluginEnabled?:boolean; files:string[]; instructions:string[]; mcp?:unknown }
const quote=(value:string):string=>`'${value.replace(/'/g,"'\\''")}'`;
async function exists(path:string):Promise<boolean>{try{await access(path);return true;}catch{return false;}}
async function json(path:string):Promise<Record<string,unknown>>{try{return object(JSON.parse(await readFile(path,'utf8')));}catch(error){if(object(error).code==='ENOENT')return {};throw error;}}
function targetPath(profile:AdapterProfile,relative:string,options:Options):string{
 const home=options.home ?? homedir();
 if(profile.id==='grok-build'&&relative.startsWith('.grok/'))return join(grokHome(home),relative.slice(6));
 if(!options.home){
  const overrides:Record<string,[string,string]>={'codex-cli':['CODEX_HOME','.codex'],'copilot-cli':['COPILOT_HOME','.copilot'],'kimi-code':['KIMI_CODE_HOME','.kimi-code'],'workbuddy':['WORKBUDDY_CONFIG_DIR','.workbuddy'],'codebuddy-cli':['CODEBUDDY_CONFIG_DIR','.codebuddy']};
  const override=overrides[profile.id];
  if(override&&process.env[override[0]]&&relative.startsWith(override[1]+'/'))return join(process.env[override[0]]!,relative.slice(override[1].length+1));
 }
 return join(home,relative);
}
function eventMap(config:Record<string,unknown>,id:string,create:boolean):Record<string,unknown>{
 if(id==='factory-droid')return config;
 if(id==='antigravity-cli'||id==='antigravity-app'){
  const key=antigravityGroup(id);
  if(create)config[key]??={};
  return object(config[key]);
 }
 if(create)config.hooks??={};
 const hooks=object(config.hooks);
 if(id==='zcode'){if(create)hooks.events??={};return object(hooks.events);}
 return hooks;
}
export async function hookNodeExecutable(executable=process.execPath):Promise<string>{
 const match=executable.match(/^(.*)\/Cellar\/([^/]+)\/[^/]+\/bin\/node$/);
 if(!match)return executable;
 // Keep Homebrew's stable link instead of resolving it back into a versioned Cellar path.
 const current=await realpath(executable);
 for(const candidate of [join(match[1]!,'opt',match[2]!,'bin/node'),join(match[1]!,'bin/node')]){
  try{if(await realpath(candidate)===current)return candidate;}catch{/* Stable link absent. */}
 }
 return executable;
}
async function handlers(profile:AdapterProfile):Promise<Record<string,unknown>>{
 const executable=await hookNodeExecutable();
 const entry=fileURLToPath(packageModule(`adapters/${profile.id}/index`));
 return Object.fromEntries((hookEvents[profile.id] ?? []).map(event=>{
  const command=`${quote(executable)} ${quote(entry)} ${quote(event)}`;
  // All callbacks share the same work deadline and reserve time for stdout delivery.
  const handler={type:'command',command,timeout:submitHookTimeoutSeconds};
  const matcher=event==='PreToolUse' && integrations.get(profile.id)?.preToolMatcher;
  if(matcher)return [event,{matcher:matcher.source,hooks:[handler]}];
  if((profile.id==='codex-cli'||profile.id==='workbuddy')&&event==='PreToolUse')return [event,{matcher:'Bash',hooks:[handler]}];
  if(profile.id==='cursor-cli')return [event,{command}];
  if(profile.id==='copilot-cli')return [event,{type:'command',exec:executable,args:[entry,event],timeoutSec:handler.timeout}];
  if(profile.id==='zcode')return [event,{hooks:[{type:'process',command:executable,args:[entry,event],timeoutMs:handler.timeout*1000}]}];
  if(profile.id.startsWith('antigravity-')&&!event.includes('ToolUse'))return [event,handler];
  return [event,{hooks:[handler]}];
 }));
}
function kimiBlock(entries:Record<string,unknown>):string{
 return `# ${marker}:start\n`+Object.entries(entries).map(([event,value])=>{
  const handler=object((object(value).hooks as unknown[])[0]);
  const command=String(handler.command);
  return `[[hooks]]\nevent = ${JSON.stringify(event)}\ncommand = ${JSON.stringify(command)}\ntimeout = ${Number(handler.timeout)}\n`;
 }).join('\n')+`# ${marker}:end\n`;
}
function stripKimi(text:string):string{return text.replace(new RegExp(`(?:\\n)?# ${marker}:start\\n[\\s\\S]*?# ${marker}:end\\n?`,'g'),'');}
async function prepareSkills(profile:AdapterProfile,options:Options,previous:Record<string,unknown>):Promise<Array<{path:string;text:string}>>{
 const root=profile.id==='qwenwork-cn'
  ? await qwenworkSkills(options.home??homedir(),skillRoot(previous,'')||options.skillDirectory)
  : profile.id==='grok-build'||integrations.has(profile.id) ? targetPath(profile,profile.skillPath,options)
  : skillRoot(previous,targetPath(profile,profile.skillPath,options));
 if(profile.id==='qwenwork-cn'&&options.skillDirectory!==undefined
  &&await installPath(root)!==await installPath(await qwenworkSkills(options.home??homedir(),options.skillDirectory)))
  throw new Error('Updates must retain the original Skill directory; uninstall the old integration before installing for another account directory.');
 return skillBundle(root);
}

async function prepareAdapterBase(id:string,options:Options):Promise<InstallPlan>{
 const profile=getProfile(id);const home=options.home??homedir();const cwd=options.cwd??process.cwd();
 if(options.skillDirectory!==undefined&&id!=='qwenwork-cn')throw new Error('Only the Qianwen Office integration supports a custom personal Skill directory');
 if(id==='prime-agent')return (await import('./prime-agent/install.ts')).preparePrime(options);
 if(profile.kind!=='hook'){
  const {prepareNative}=await import('./_shared/native-install.ts');return prepareNative(profile,{home,cwd,executable:await hookNodeExecutable(),dshHome:options.dshHome??(options.home?undefined:process.env.DSH_HOME)});
 }
 const path=manifestPath(profile,home),previous=await json(path);
 const writes=await prepareSkills(profile,options,previous),entries=await handlers(profile);
 const skills=writes.map(file=>({path:file.path,hash:digest(file.text)})),skill=skills[0]!;
 const manifest:Manifest={skillFile:skill.path,skillHash:skill.hash,skillFiles:skills};
 const configs:InstallPlan['configs']=[];
 if(profile.configPath){
  const path=id!=='grok-build'&&typeof previous.configPath==='string'?previous.configPath:targetPath(profile,profile.configPath,options);
  if(id==='grok-build')await moveGrokHooks(previous,path,configs);
  manifest.configPath=path;
  const before=await readText(path);
  let text:string;
  if(id==='kimi-code'){
   if(before&&previous.entries&&before.includes(`# ${marker}:start`)&&!before.includes(kimiBlock(object(previous.entries))))throw new Error(`MemOS hook configuration was modified: ${path}`);
   text=stripKimi(before??'')+'\n'+kimiBlock(entries);
  }else{
   const config=before?.trim()?JSON.parse(before):{};
   if(config===null||typeof config!=='object'||Array.isArray(config))throw new Error(`Invalid configuration object in ${path}`);
   for(const value of id==='factory-droid'?[]:id.startsWith('antigravity-')?[config[antigravityGroup(id)]]:id==='zcode'?[config.hooks,object(config.hooks).events]:[config.hooks]){
    if(value!==undefined&&(value===null||typeof value!=='object'||Array.isArray(value)))throw new Error(`Invalid hook configuration object in ${path}`);
   }
   if(id==='qwenwork-cn'&&(config.disableAllHooks===true||object(config.hooksConfig).enabled===false||object(config.hooksConfig).headlessFastMode===true))throw new Error('QwenWork user hooks are disabled; enable them in the host configuration before installing');
   const map=eventMap(config,id,true);
   for(const event of new Set([...Object.keys(object(previous.entries)),...Object.keys(entries)])){
    const existing=map[event];if(existing!==undefined&&!Array.isArray(existing))throw new Error(`Invalid ${event} hook list in ${path}`);
    const previousEntry=object(previous.entries)[event],entry=entries[event];
    const retained=(Array.isArray(existing)?existing:[]).filter(value=>JSON.stringify(value)!==JSON.stringify(previousEntry)&&JSON.stringify(value)!==JSON.stringify(entry));
    if(entry!==undefined)retained.push(entry);
    if(retained.length)map[event]=retained;else delete map[event];
   }
   if(['cursor-cli','copilot-cli','trae'].includes(id))config.version??=1;
   if(id==='zcode'){const hooks=object(config.hooks);manifest.previousEnabled=Object.keys(previous).length?previous.previousEnabled:hooks.enabled;hooks.enabled=true;}
   text=JSON.stringify(config,null,2)+'\n';
  }
  manifest.entries=entries;configs.push({path,text,before});
 }
 const nativeFiles:Array<{path:string;hash:string}>=[];
 if(id==='copilot-cli'){
  const entry=packageModule('adapters/copilot-cli/extension/index').href;
  const path=targetPath(profile,'.copilot/extensions/memos-project-memory/extension.mjs',options);
  const text=`import {joinSession} from '@github/copilot-sdk/extension';\nimport {startCopilot} from ${JSON.stringify(entry)};\nawait startCopilot(joinSession);\n`;
  writes.push({path,text});nativeFiles.push({path,hash:digest(text)});
 }
 if(id==='codex-cli' && (options.codexShellOnly ?? previous.codexShellOnly) === true)manifest.codexShellOnly=true;
 const plan:InstallPlan={id,path,previous,manifest:{...manifest,...(nativeFiles.length?{files:nativeFiles}:{})},writes,configs,
  ...(id==='codex-cli'?{skillRoots:[targetPath(profile,profile.skillPath,options),targetPath(profile,'.codex/skills',options)]}:{}),
  instructions:[...(profile.limitations??[]),'Start a new Agent session or reload integration settings. If the host requests approval, review the MemOS integration and follow its authorization prompts.']};
 if(id==='workbuddy')await (await import('./workbuddy/install.ts')).prepareWorkbuddyNative(plan,await hookNodeExecutable());
 return plan;
}

/** Every adapter kind, including native extensions and Prime, passes this installation boundary. */
async function prepareAdapter(id:string,options:Options):Promise<InstallPlan>{
 const plan=await prepareAdapterBase(id,options);
 const {version}=JSON.parse(await readFile(new URL('package.json',resourceRoot),'utf8'));
 if(typeof version!=='string'||!version.trim())throw new Error('The installed plugin package has no version');
 plan.manifest!.pluginVersion=version;
 // Native extensions and Skills share the same installation clock as Hook adapters.
 plan.manifest!.installedAt ??= captureInstallation(id,options.home)?.installedAt ?? new Date().toISOString();
 try{await prepareMcpInstallation(plan,{home:options.home??homedir(),
  executable:await hookNodeExecutable(),entry:fileURLToPath(packageModule('mcp/server')),
  path:relative=>targetPath(getProfile(id),relative,options),dshHome:options.dshHome??(options.home?undefined:process.env.DSH_HOME)});}
 catch(error){
  if(!(error instanceof McpConfigurationUnavailable))throw error;
  plan.manifest!.mcp={status:'failed',error:error.message};
  plan.instructions.push('MCP registration failed: '+error.message);
 }
 await integrations.get(id)?.prepare(plan,options.home??homedir());
 return plan;
}

/** Serialize deployment and Viewer installation, including their read/prepare phase. */
async function withInstallLock<T>(home:string,action:()=>Promise<T>):Promise<T>{
 const path=join(home,'.memos-project-memory/adapters/install.lock');
 await mkdir(dirname(path),{recursive:true});
 let lock;
 try{lock=await open(path,'wx',0o600);}catch(error){
  if(object(error).code!=='EEXIST')throw error;
  throw new Error(`Another MemOS installation is running or left a lock: ${path} (PID ${(await readText(path))?.trim()||'unknown'}). If it exited unexpectedly, inspect and remove the stale lock before retrying.`);
 }
 try{await lock.writeFile(String(process.pid));return await action();}
 finally{await lock.close();await rm(path,{force:true});}
}

function hostVersion(version: string | null) {
  return version?.match(/(?:^|\s)v?(\d+\.\d+\.\d+)(?=$|\s|\+)/)?.[1];
}

function meetsMinimumVersion(version: string | null, minimumVersion: string): boolean {
  const actual = hostVersion(version)?.split('.').map(Number);
  if (!actual) return false;
  for (const [index,minimum] of minimumVersion.split('.').map(Number).entries()) {
    if (actual[index]!==minimum) return actual[index]!>minimum;
  }
  return true;
}

async function warnHostVersion(profile: AdapterProfile, version: string | null) {
 const detected=hostVersion(version)??'unknown';
 const message=`${profile.name} ${profile.minimumVersion} or newer is required. Detected version: ${detected}. Integration left unchanged.`;
 await warn(`${profile.id}: ${message}`);
 return message;
}

async function verifyGrok(plan:InstallPlan,command:string|undefined,home:string){
 const route=await checkGrokRoute(command,home,await hookNodeExecutable(),fileURLToPath(packageModule('mcp/server')));
 if(route!=='verified')plan.instructions.push(grokWarnings[route]);
 return {...object(plan.manifest?.mcp),route};
}

export async function installAdapter(id:string,options:Options={}):Promise<InstallResult>{
 const home=options.home??homedir();
 return withInstallLock(home,async()=>{
  const hosts=['cursor-cli','grok-build'].includes(id)?await detectCursorHosts():undefined;
  if(id==='cursor-cli'&&!hosts?.legacy)throw new Error(hosts?.unified
   ?'This CLI uses Grok Build. Install grok-build instead.'
   :`Legacy Cursor CLI requires a verified build before ${cursorCutoverDate}.`);
  const profile=getProfile(id);
  if(profile.minimumVersion){
   const {version}=await detectAgent(profile);
   if(!meetsMinimumVersion(version,profile.minimumVersion))throw new Error(await warnHostVersion(profile,version));
  }
  const host=profile.command==='opencode'?(await openCodeHosts()).get(id):undefined;
  if(profile.command==='opencode'&&!host)throw new Error('No verified OpenCode host matching '+id);
  const plan=await prepareAdapter(id,options);
  if(host)plan.manifest!.host=host;
  const others=await Promise.all(profiles.filter(profile=>profile.id!==id).map(profile=>json(manifestPath(profile,home))));
  await commitInstallPlans([plan],others);
  const mcp=id==='grok-build'?await verifyGrok(plan,hosts?.grokCommand,home):plan.manifest?.mcp;
  if(id==='grok-build'&&hosts?.canRetireCursor&&object(mcp).route==='verified')
   await removeAdapter('cursor-cli',options);
  const integration=integrations.get(id);
  return {installed:true,files:[...plan.writes,...plan.configs].map(file=>file.path),instructions:plan.instructions,mcp,
   ...integration&&{pluginEnabled:await integration.pluginEnabled(home).catch(()=>false)}};
 });
}

/** Reconcile recorded integrations against the default deployment list under one installation lock. */
export async function deployAdapters(options:Options & {preserveManual?:boolean}={}){
 const home=options.home??homedir();
 return withInstallLock(home,async()=>{
  const results:Array<{id:string;status:'updated'|'unchanged'|'uninstalled'|'skipped'|'failed';error?:string;instructions?:string[]}>=[];
  const directory=join(home,'.memos-project-memory/adapters');
  for(const name of (await readdir(directory)).filter(name=>name.endsWith('.json')).sort()){
   const id=name.slice(0,-5);
   // Antigravity is managed manually, including removal.
   if(options.preserveManual||id==='antigravity-cli'||defaultAdapterIds.includes(id))continue;
   try{
    const removed=await removeAdapter(id,options);
    results.push({id,status:'uninstalled',instructions:removed.instructions});
   }catch(error){results.push({id,status:'failed',error:String(error)});}
  }
  const updates:Array<{id:string;previous:Record<string,unknown>;paths:Set<string>;plan?:InstallPlan;error?:string}>=[];
  const [hosts,openCode]=await Promise.all([detectCursorHosts(),openCodeHosts()]);
  for(const id of defaultAdapterIds){
   let previous:Record<string,unknown>={};
   try{
    const profile=getProfile(id);
    const binary=openCode.get(id);
    const host=profile.command==='opencode'?{detected:!!binary,version:binary?.version??null}:await detectAgent(profile,hosts,options.home);
    if(!host.detected){
     results.push({id,status:'skipped',instructions:[id==='cursor-cli'&&hosts.unknownCursor
      ?'Cursor version could not be verified. Existing integration was left unchanged.'
      :id==='cursor-cli'&&hosts.unified
      ?'Unified CLI detected. Grok Build owns this integration.'
      :'Host command not found; existing integration was left unchanged.']});
     continue;
    }
    if(profile.minimumVersion&&!meetsMinimumVersion(host.version,profile.minimumVersion)){
     results.push({id,status:'skipped',instructions:[await warnHostVersion(profile,host.version)]});
     continue;
    }
    previous=await json(manifestPath(profile,home));
    // Prefer v2 on first deployment. Never replace an existing OpenCode installation.
    if(binary&&openCode.size>1&&previous.installed!==true
       &&(id==='opencode-v1'||adapterConfigured('opencode-v1',home))){
     results.push({id,status:'skipped',instructions:['To use both OpenCode versions, install this one with separate configuration and data directories.']});
     continue;
    }
    const paths=new Set(await Promise.all(recordedPaths(previous).map(installPath)));
    const update={id:profile.id,previous,paths} as typeof updates[number];
    updates.push(update);
    try{
     update.plan=await prepareAdapter(profile.id,{...options,codexShellOnly:false});
     if(binary)update.plan.manifest!.host=binary;
     for(const file of [...update.plan.writes,...update.plan.configs])paths.add(await installPath(file.path));
    }catch(error){update.error=String(error);}
   }catch(error){results.push({id,status:'failed',error:String(error)});}
  }
  const pending=new Set(updates);
  while(pending.size){
   const group=[pending.values().next().value!];pending.delete(group[0]!);
   // Transitive closure: one Agent can connect several otherwise distinct file sets.
   for(let i=0;i<group.length;i++)for(const update of pending){
    if([...update.paths].some(path=>group[i]!.paths.has(path))){group.push(update);pending.delete(update);}
   }
   try{
    const failed=group.find(update=>update.error);
    if(failed)throw new Error(`${failed.id}: ${failed.error}`);
    const others=await Promise.all((await readdir(directory)).filter(name=>name.endsWith('.json')&&!group.some(update=>name===`${update.id}.json`)).map(name=>json(join(directory,name))));
    const changed=await commitInstallPlans(group.map(update=>update.plan!),others);
    for(const update of group)results.push({id:update.id,status:changed.has(update.id)?'updated':'unchanged',instructions:update.plan!.instructions});
   }catch(error){for(const update of group)results.push({id:update.id,status:'failed',error:String(error)});}
  }
  const grok=updates.find(u=>u.id==='grok-build')?.plan;
  const checked=grok&&results.some(r=>r.id==='grok-build'&&['updated','unchanged'].includes(r.status))
    ?await verifyGrok(grok,hosts.grokCommand,home):undefined;
  if(hosts.canRetireCursor&&checked?.route==='verified'
     &&await adapterInstalled(getProfile('cursor-cli'),options)){
   const result=results.find(r=>r.id==='cursor-cli')!;
   try{
    await removeAdapter('cursor-cli',options);
    Object.assign(result,{status:'uninstalled',instructions:['Replaced by Grok Build.']});
   }catch(error){Object.assign(result,{status:'failed',error:String(error)});}
  }
  return results;
 });
}
export async function uninstallAdapter(id:string,options:Options={}):Promise<InstallResult>{
 return withInstallLock(options.home??homedir(),()=>removeAdapter(id,options));
}
async function removeAdapter(id:string,options:Options):Promise<InstallResult>{
 const profile=getProfile(id);const home=options.home??homedir();
 const path=manifestPath(profile,home);const manifest=await json(path);const files:string[]=[];
 if(!Object.keys(manifest).length)return {installed:false,files,instructions:[]};
 const names=await readdir(dirname(path));
 const others=await Promise.all(names.filter(name=>name.endsWith('.json')&&name!==`${id}.json`).map(name=>json(join(dirname(path),name))));
 const removable=await unsharedFiles(manifest,others);
 const configs:InstallPlan['configs']=[];
 const codex=manifest.codexConfig as CodexMcpConfig|undefined;
 const codexBefore=codex?await readText(codex.path):null;
 const codexAfter=codex?removeCodexMcp(codexBefore??'',codex):null;
 if(codex&&codexBefore!==null&&codexAfter!==codexBefore){
  configs.push({path:codex.path,text:codexAfter!,before:codexBefore});
 }
 if(typeof manifest.configPath==='string'&&await exists(manifest.configPath)){
  const configPath=manifest.configPath;
  const before=await readFile(configPath,'utf8');
  if(id==='kimi-code')configs.push({path:configPath,text:stripKimi(before),before});
  else{
   const config=before.trim()?JSON.parse(before):{};
   if(!config||typeof config!=='object'||Array.isArray(config))throw new Error(`Invalid configuration object in ${configPath}`);
   const map=eventMap(config,id,false);
   for(const[event,entry]of Object.entries(object(manifest.entries))){
    if(Array.isArray(map[event])){map[event]=(map[event] as unknown[]).filter(value=>JSON.stringify(value)!==JSON.stringify(entry));if(!(map[event] as unknown[]).length)delete map[event];}
   }
   if(id.startsWith('antigravity-')&&!Object.keys(map).length)delete config[antigravityGroup(id)];
   if(id==='zcode'&&object(config.hooks).enabled===true){if(Object.hasOwn(manifest,'previousEnabled'))object(config.hooks).enabled=manifest.previousEnabled;else delete object(config.hooks).enabled;}
   configs.push({path:configPath,text:JSON.stringify(config,null,2)+'\n',before});
  }
 }
 await prepareMcpRemoval({id,path,previous:manifest,manifest:null,writes:[],configs,instructions:[]});
 if(id==='workbuddy')await (await import('./workbuddy/install.ts')).removeWorkbuddyNative({id,path,previous:manifest,manifest:null,writes:[],configs,instructions:[]});
 if(manifest.dshConfig){
  const config=manifest.dshConfig as DshConfig;
  const before=await readText(config.path);
  if(before!==null){
   const prior=configs.find(file=>file.path===config.path);
   const text=prior?.text??before;
   if(!text.includes(config.block))throw new Error('DSH configuration was modified');
   const remaining=text.replace(config.block,'');
   const meaningful=remaining.split('\n').some(line=>line.trim()&&!line.trimStart().startsWith('#'));
   const after=meaningful?remaining:remaining+'\n[]\n';
   if(prior)prior.text=after;else configs.push({path:config.path,text:after,before});
  }
 }
 const owned=[];
 for(const file of removable){const current=await readText(file.path);if(current!==null&&digest(current)===file.hash)owned.push(file.path);}
 const plan:InstallPlan={id,path,previous:manifest,manifest:null,writes:[],configs,instructions:[]};
 await integrations.get(id)?.prepare(plan,home);
 await commitInstallPlans([plan],others);
 return {installed:false,files:[...configs.map(file=>file.path),...owned],instructions:[...plan.instructions,...(id==='deepseek-harness'?['Restart DSH to complete removal.']:[])]};
}

export async function adapterInstalled(profile:AdapterProfile,options:Options={}):Promise<boolean>{
 return adapterConfigured(profile.agentId, options.home);
}
/** Project discovery needs installation metadata, not host process/version probes. */
export async function listInstalledAgents(options:Options={}):Promise<Array<AdapterProfile&{installed:true}>>{
 const installed=await Promise.all(profiles.map(profile=>adapterInstalled(profile,options)));
 return profiles.filter((_,index)=>installed[index]).map(profile=>({...profile,installed:true}));
}
// 3564be9 is a build hash, not an ordered version. Only earlier dated builds are legacy.
async function detectCursorHosts(){
 const seen=new Set<string>();
 let unknownCursor=false;
 let grokPath:string|undefined,grokCommand:string|undefined;
 let legacy:string|undefined, unified:string|undefined, grok:string|undefined, cursorUnified:string|undefined;
 for(const command of ['grok','agent','cursor-agent']){
  let path:string|undefined;
  for(const dir of (process.env.PATH??'').split(delimiter)){
   try{const file=join(dir,command);await access(file,1);path=await realpath(file);break;}catch{/* next PATH entry */}
  }
  if(!path)continue;
  if(seen.has(path)){
   // A Cursor alias can explain a disabled card without changing deployment ownership.
   if(path===grokPath)cursorUnified??=grok;
   continue;
  }
  seen.add(path);
  try{
   const output=await run(command,['--version'],{timeout:2500,maxBuffer:8192});
   const version=(output.stdout||output.stderr).trim().split('\n')[0];
   if(!version){if(command!=='grok')unknownCursor=true;continue;}
   const date=version.match(/\b(20\d\d\.\d\d\.\d\d)-[a-f0-9]+\b/i)?.[1];
   if(command==='grok'){grok=version;grokPath=path;grokCommand=command;}
   if(/\[unified\]/i.test(version)||path.includes('/.grok/')||date&&date>=cursorCutoverDate
     ||command!=='grok'&&/\bgrok\b/i.test(version)){
    unified??=version;grokCommand??=command;
    if(command!=='grok'&&(!cursorUnified||date))cursorUnified=version;
   }else if(command!=='grok'&&date)legacy??=version;
   else if(command!=='grok')unknownCursor=true;
  }catch{if(command!=='grok')unknownCursor=true;}
 }
 // A failed version probe must never retire a potentially independent installation.
 const canRetireCursor=!!unified&&!legacy&&!unknownCursor;
 return {legacy,unified,grok:grok??unified,cursorUnified,grokCommand,unknownCursor,canRetireCursor};
}
async function detectAgent(profile:AdapterProfile,hosts?:Awaited<ReturnType<typeof detectCursorHosts>> | ReturnType<typeof detectCursorHosts>,home?:string):Promise<{detected:boolean;version:string|null}>{
  if(profile.id==='antigravity-app'){
   const {antigravityProjects}=await import('./antigravity-app/projects.ts');
   const detected=antigravityProjects(home).available() || !home && await exists('/Applications/Antigravity.app');
   const version=!home && detected && process.platform==='darwin'
    ? await run('plutil',['-extract','CFBundleShortVersionString','raw','/Applications/Antigravity.app/Contents/Info.plist']).then(r=>r.stdout.trim(),()=>null) : null;
   return {detected,version};
  }
  const integration=integrations.get(profile.id);
  if(integration)return integration.detect();
  if(profile.id==='cursor-cli'||profile.id==='grok-build'){
   const {legacy,grok}=await (hosts??detectCursorHosts());
   const version=(profile.id==='cursor-cli'?legacy:grok)??null;
   return {detected:!!version,version};
  }
  let version:string|null=null;let detected=false;let failure:unknown;
  if(!['doubao-work','qwenwork-cn'].includes(profile.id))try{const result=await run(profile.command,['--version'],{timeout:2500,maxBuffer:8192});detected=true;version=(result.stdout||result.stderr).trim().split('\n')[0]??null;}catch(error){if(object(error).code!=='ENOENT')failure=error;}
  if(!detected&&process.platform==='darwin'&&['workbuddy','doubao-work','qwenwork-cn'].includes(profile.id)){
   const bundle=profile.id==='doubao-work'?'DoubaoWork':profile.id==='qwenwork-cn'?'QwenWorkCN':'WorkBuddy';
   try{const output=await run('plutil',['-extract','CFBundleShortVersionString','raw',`/Applications/${bundle}.app/Contents/Info.plist`]);version=output.stdout.trim();detected=!!version;}catch{/* Desktop absent. */}
  }
  if(!detected&&failure)throw failure;
  return {detected,version};
}
export async function listAgents(options:Options & {defaultsOnly?:boolean}={}):Promise<Array<AdapterProfile&{route:string;detected:boolean;version:string|null;installed:boolean;pluginEnabled?:boolean;support:string;versionBefore?:string}>>{
 const hosts=detectCursorHosts();
 const available=profiles.filter(profile=>!options.defaultsOnly||defaultAdapterIds.includes(profile.id));
 const openCode=openCodeHosts();
 const rows=await Promise.all(available.map(async profile=>{
  const binary=profile.command==='opencode'?(await openCode).get(profile.id):undefined;
  const {detected,version}=profile.command==='opencode'?{detected:!!binary,version:binary?.version??null}
   :await detectAgent(profile,hosts,options.home).catch(()=>({detected:false,version:null}));
  const installed=await adapterInstalled(profile,options);
  if(profile.id==='cursor-cli'){
   const {legacy,cursorUnified}=await hosts;
   const cursorVersion=legacy??cursorUnified??null;
   if(!cursorVersion&&!installed)return undefined;
   return {...profile,route:profile.kind,installed,detected:!!cursorVersion,version:cursorVersion,versionBefore:cursorCutoverDate,
    support:legacy?'range-matched':cursorUnified?'incompatible':'not-detected'};
  }
  if(profile.minimumVersion)return {...profile,route:profile.kind,detected,version,installed,
    support:!detected?'not-detected':meetsMinimumVersion(version,profile.minimumVersion)?'range-matched':'incompatible'};
  const matched=version!==null&&profile.versions.some(candidate=>version!.split(/\s+/).includes(candidate)||version!.split(/\s+/).includes(`v${candidate}`));
  const integration=integrations.get(profile.id);
  const activation=integration?{pluginEnabled:installed&&detected&&await integration.pluginEnabled(options.home).catch(()=>false)}:{};
  return {...profile,...activation,route:profile.kind,detected,version,installed,support:!detected?'not-detected':matched?'version-matched':'unverified'};
 }));
 return rows.filter(row=>row!==undefined);
}
