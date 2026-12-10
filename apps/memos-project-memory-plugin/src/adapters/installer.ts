import { readFileSync } from 'node:fs';
import { access, mkdir, readFile, readdir, writeFile, rm, realpath, open } from 'node:fs/promises';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { profiles, getProfile } from './registry.ts';
import { skillBundle } from './_shared/skill-bundle.ts';
import { hookEvents } from './_shared/hooks.ts';
import { submitHookTimeoutSeconds } from './_shared/deadline.ts';
import { object } from './_shared/transcript.ts';
import { qwenworkSkills } from './qwenwork-cn/paths.ts';
import type { AdapterProfile } from './types.ts';
import { removeDshConfig, type DshConfig } from './deepseek-harness/config.ts';
import { prepareCodexMcp, removeCodexMcp, type CodexMcpConfig } from './codex-cli/config.ts';
import { commitInstallPlans, digest, installPath, readText, recordedPaths, skillRoot, unsharedFiles, type InstallPlan } from './_shared/install-files.ts';
const run=promisify(execFile);
const marker='memos-project-memory';
interface Options { home?:string; cwd?:string; dshHome?:string; skillDirectory?:string; codexShellOnly?:boolean }
interface Manifest { configPath?:string; entries?:Record<string,unknown>; skillFile:string; skillHash:string; skillFiles?:Array<{path:string;hash:string}>; previousEnabled?:unknown; installedAt:string; codexShellOnly?:boolean; codexConfig?:CodexMcpConfig }
export interface InstallResult { installed:boolean; files:string[]; instructions:string[] }
const quote=(value:string):string=>`'${value.replace(/'/g,"'\\''")}'`;
async function exists(path:string):Promise<boolean>{try{await access(path);return true;}catch{return false;}}
async function json(path:string):Promise<Record<string,unknown>>{try{return object(JSON.parse(await readFile(path,'utf8')));}catch(error){if(object(error).code==='ENOENT')return {};throw error;}}
function targetPath(profile:AdapterProfile,relative:string,options:Options):string{
 const home=options.home ?? homedir();
 if(!options.home){
  const overrides:Record<string,[string,string]>={'codex-cli':['CODEX_HOME','.codex'],'copilot-cli':['COPILOT_HOME','.copilot'],'kimi-code':['KIMI_CODE_HOME','.kimi-code'],'workbuddy':['WORKBUDDY_CONFIG_DIR','.workbuddy'],'codebuddy-cli':['CODEBUDDY_CONFIG_DIR','.codebuddy']};
  const override=overrides[profile.id];
  if(override&&process.env[override[0]]&&relative.startsWith(override[1]+'/'))return join(process.env[override[0]]!,relative.slice(override[1].length+1));
 }
 return join(home,relative);
}
function manifestPath(profile:AdapterProfile,home:string):string{return join(home,'.memos-project-memory','adapters',`${profile.id}.json`);}
function eventMap(config:Record<string,unknown>,id:string,create:boolean):Record<string,unknown>{
 if(id==='factory-droid')return config;
 if(id==='antigravity-cli'){if(create)config[marker]??={};return object(config[marker]);}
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
 const suffix=import.meta.url.endsWith('.ts')?'ts':'js';
 const entry=fileURLToPath(new URL(`./${profile.id}/index.${suffix}`,import.meta.url));
 return Object.fromEntries((hookEvents[profile.id] ?? []).map(event=>{
  const command=`${quote(executable)} ${quote(entry)} ${quote(event)}`;
  // All callbacks share the same work deadline and reserve time for stdout delivery.
  const handler={type:'command',command,timeout:submitHookTimeoutSeconds};
  if(profile.id==='codex-cli'&&event==='PreToolUse')return [event,{matcher:'Bash',hooks:[handler]}];
  if(profile.id==='cursor-cli')return [event,{command}];
  if(profile.id==='copilot-cli')return [event,{type:'command',exec:executable,args:[entry,event],timeoutSec:handler.timeout}];
  if(profile.id==='zcode')return [event,{hooks:[{type:'process',command:executable,args:[entry,event],timeoutMs:handler.timeout*1000}]}];
  if(profile.id==='antigravity-cli'&&!event.includes('ToolUse'))return [event,handler];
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
  : skillRoot(previous,targetPath(profile,profile.skillPath,options));
 if(profile.id==='qwenwork-cn'&&options.skillDirectory!==undefined
  &&await installPath(root)!==await installPath(await qwenworkSkills(options.home??homedir(),options.skillDirectory)))
  throw new Error('Updates must retain the original Skill directory; uninstall the old integration before installing for another account directory.');
 return skillBundle(root);
}

async function prepareAdapter(id:string,options:Options):Promise<InstallPlan>{
 const profile=getProfile(id);const home=options.home??homedir();const cwd=options.cwd??process.cwd();
 if(options.skillDirectory!==undefined&&id!=='qwenwork-cn')throw new Error('Only the Qianwen Office integration supports a custom personal Skill directory');
 if(id==='prime-agent')return (await import('./prime-agent/install.ts')).preparePrime(options);
 if(profile.kind!=='hook'){
  const {prepareNative}=await import('./_shared/native-install.ts');return prepareNative(profile,{home,cwd,dshHome:options.dshHome??(options.home?undefined:process.env.DSH_HOME)});
 }
 const path=manifestPath(profile,home),previous=await json(path);
 const writes=await prepareSkills(profile,options,previous),entries=await handlers(profile);
 const skills=writes.map(file=>({path:file.path,hash:digest(file.text)})),skill=skills[0]!;
 const manifest:Manifest={skillFile:skill.path,skillHash:skill.hash,skillFiles:skills,installedAt:typeof previous.installedAt==='string'?previous.installedAt:new Date().toISOString()};
 const configs:InstallPlan['configs']=[];
 if(profile.configPath){
  const path=typeof previous.configPath==='string'?previous.configPath:targetPath(profile,profile.configPath,options);
  manifest.configPath=path;
  const before=await readText(path);
  let text:string;
  if(id==='kimi-code'){
   if(before&&previous.entries&&before.includes(`# ${marker}:start`)&&!before.includes(kimiBlock(object(previous.entries))))throw new Error(`MemOS hook configuration was modified: ${path}`);
   text=stripKimi(before??'')+'\n'+kimiBlock(entries);
  }else{
   const config=before===null?{}:JSON.parse(before);
   if(config===null||typeof config!=='object'||Array.isArray(config))throw new Error(`Invalid configuration object in ${path}`);
   for(const value of id==='factory-droid'?[]:id==='antigravity-cli'?[config[marker]]:id==='zcode'?[config.hooks,object(config.hooks).events]:[config.hooks]){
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
 if(id==='codex-cli' && (options.codexShellOnly ?? previous.codexShellOnly) === true){
  manifest.codexShellOnly=true;
  // Preserve ownership of an earlier combined installation without editing its configuration.
  if(previous.codexConfig)manifest.codexConfig=previous.codexConfig as CodexMcpConfig;
 }else if(id==='codex-cli'){
  const executable=await hookNodeExecutable(),suffix=import.meta.url.endsWith('.ts')?'ts':'js';
  const entry=fileURLToPath(new URL(`./codex-cli/mcp.${suffix}`,import.meta.url));
  const prior=previous.codexConfig as CodexMcpConfig|undefined;
  const prepared=await prepareCodexMcp(prior?.path??targetPath(profile,'.codex/config.toml',options),executable,entry,prior);
  manifest.codexConfig=prepared.config;configs.push(prepared.write);
 }
 return {id,path,previous,manifest:{...manifest},writes,configs,
  ...(id==='codex-cli'?{skillRoots:[targetPath(profile,profile.skillPath,options),targetPath(profile,'.codex/skills',options)]}:{}),
  instructions:[...(profile.limitations??[]),'Start a new Agent session or reload integration settings. If the host requests approval, review the MemOS integration and follow its authorization prompts.']};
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

export async function installAdapter(id:string,options:Options={}):Promise<InstallResult>{
 const home=options.home??homedir();
 return withInstallLock(home,async()=>{
  const plan=await prepareAdapter(id,options);
  const others=await Promise.all(profiles.filter(profile=>profile.id!==id).map(profile=>json(manifestPath(profile,home))));
  await commitInstallPlans([plan],others);
  return {installed:true,files:[...plan.writes,...plan.configs].map(file=>file.path),instructions:plan.instructions};
 });
}

/** Recorded installations include damaged Skills that health checks intentionally exclude. */
export async function updateInstalledAdapters(options:Options={}):Promise<Array<{id:string;status:'updated'|'unchanged'|'failed';error?:string;instructions?:string[]}>>{
 const home=options.home??homedir();
 return withInstallLock(home,async()=>{
  const updates:Array<{id:string;previous:Record<string,unknown>;paths:Set<string>;plan?:InstallPlan;error?:string}>=[];
  for(const profile of profiles){
   let previous:Record<string,unknown>={};
   try{
    previous=await json(manifestPath(profile,home));
    if(!Object.keys(previous).length||previous.installed===false)continue;
    const paths=new Set(await Promise.all(recordedPaths(previous).map(installPath)));
    const update={id:profile.id,previous,paths} as typeof updates[number];
    updates.push(update);
    try{
     update.plan=await prepareAdapter(profile.id,options);
     for(const file of [...update.plan.writes,...update.plan.configs])paths.add(await installPath(file.path));
    }catch(error){update.error=String(error);}
   }catch(error){updates.push({id:profile.id,previous,paths:new Set(),error:String(error)});}
  }
  const results:Array<{id:string;status:'updated'|'unchanged'|'failed';error?:string;instructions?:string[]}>=[];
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
    const changed=await commitInstallPlans(group.map(update=>update.plan!),updates.filter(update=>!group.includes(update)).map(update=>update.previous));
    for(const update of group)results.push({id:update.id,status:changed.has(update.id)?'updated':'unchanged',instructions:update.plan!.instructions});
   }catch(error){for(const update of group)results.push({id:update.id,status:'failed',error:String(error)});}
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
   const config=JSON.parse(before);
   if(!config||typeof config!=='object'||Array.isArray(config))throw new Error(`Invalid configuration object in ${configPath}`);
   const map=eventMap(config,id,false);
   for(const[event,entry]of Object.entries(object(manifest.entries))){
    if(Array.isArray(map[event])){map[event]=(map[event] as unknown[]).filter(value=>JSON.stringify(value)!==JSON.stringify(entry));if(!(map[event] as unknown[]).length)delete map[event];}
   }
   if(id==='antigravity-cli'&&!Object.keys(map).length)delete config[marker];
   if(id==='zcode'&&object(config.hooks).enabled===true){if(Object.hasOwn(manifest,'previousEnabled'))object(config.hooks).enabled=manifest.previousEnabled;else delete object(config.hooks).enabled;}
   configs.push({path:configPath,text:JSON.stringify(config,null,2)+'\n',before});
  }
 }
 if(id==='codex-cli'){
  const owned=[];
  for(const file of removable){const current=await readText(file.path);if(current!==null&&digest(current)===file.hash)owned.push(file.path);}
  await commitInstallPlans([{id,path,previous:manifest,manifest:null,writes:[],configs,instructions:[]}],others);
  return {installed:false,files:[...configs.map(file=>file.path),...owned],instructions:[]};
 }
 if(manifest.dshConfig){
  const config=manifest.dshConfig as DshConfig;
  await removeDshConfig(config);files.push(config.path);
 }
 for(const config of configs){await writeFile(config.path,config.text);files.push(config.path);}
 for(const file of removable){
  const current=await readText(file.path);
  if(current!==null&&digest(current)===file.hash){await rm(file.path);files.push(file.path);}
 }
 await rm(path,{force:true});
 return {installed:false,files,instructions:id==='deepseek-harness'?['Restart DSH to complete removal.']:[]};
}

export function adapterConfigured(agentType: string, home = homedir()): boolean {
 const profile = profiles.find(profile => profile.agentId === agentType);
 if (!profile) return false;
 try {
  const manifest = JSON.parse(readFileSync(manifestPath(profile, home), 'utf8'));
  return !!manifest && typeof manifest === 'object' && !Array.isArray(manifest)
   && Object.keys(manifest).length > 0 && manifest.installed !== false;
 } catch { return false; }
}
export async function adapterInstalled(profile:AdapterProfile,options:Options={}):Promise<boolean>{
 return adapterConfigured(profile.agentId, options.home);
}
/** Project discovery needs installation metadata, not host process/version probes. */
export async function listInstalledAgents(options:Options={}):Promise<Array<AdapterProfile&{installed:true}>>{
 const installed=await Promise.all(profiles.map(profile=>adapterInstalled(profile,options)));
 return profiles.filter((_,index)=>installed[index]).map(profile=>({...profile,installed:true}));
}
export async function listAgents():Promise<Array<AdapterProfile&{route:string;detected:boolean;version:string|null;installed:boolean;support:string}>>{
 return Promise.all(profiles.map(async profile=>{
  let version:string|null=null;let detected=false;
  if(!['doubao-work','qwenwork-cn'].includes(profile.id))try{const result=await run(profile.command,['--version'],{timeout:2500,maxBuffer:8192});detected=true;version=(result.stdout||result.stderr).trim().split('\n')[0]??null;}catch{/* Not installed or no version probe supported. */}
  if(!detected&&process.platform==='darwin'&&['workbuddy','doubao-work','qwenwork-cn'].includes(profile.id)){
   const bundle=profile.id==='doubao-work'?'DoubaoWork':profile.id==='qwenwork-cn'?'QwenWorkCN':'WorkBuddy';
   try{const output=await run('plutil',['-extract','CFBundleShortVersionString','raw',`/Applications/${bundle}.app/Contents/Info.plist`]);version=output.stdout.trim();detected=!!version;}catch{/* Desktop absent. */}
  }
  const installed=await adapterInstalled(profile);
  const matched=version!==null&&profile.versions.some(candidate=>version!.split(/\s+/).includes(candidate)||version!.split(/\s+/).includes(`v${candidate}`));
  return {...profile,route:profile.kind,detected,version,installed,support:!detected?'not-detected':matched?'version-matched':'unverified'};
 }));
}
