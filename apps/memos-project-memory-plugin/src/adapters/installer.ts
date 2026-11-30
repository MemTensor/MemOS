import { access, mkdir, readFile, writeFile, rm, realpath, open } from 'node:fs/promises';
import { readFileSync, readdirSync, realpathSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, isAbsolute, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { profiles, getProfile } from './registry.ts';
import { hookEvents } from './_shared/hooks.ts';
import { object } from './_shared/transcript.ts';
import type { AdapterProfile } from './types.ts';
import { commitInstallPlans, digest, installPath, readText, recordedPaths, skillRoot, type InstallPlan } from './_shared/install-files.ts';
const run=promisify(execFile);
const marker='memos-project-memory';
interface Options { home?:string; cwd?:string; dshHome?:string }
interface Manifest { configPath?:string; entries?:Record<string,unknown>; skillFile:string; skillHash:string; skillFiles?:Array<{path:string;hash:string}>; previousEnabled?:unknown; installedAt:string }
export interface InstallResult { installed:boolean; files:string[]; instructions:string[] }
const quote=(value:string):string=>`'${value.replace(/'/g,"'\\''")}'`;
async function exists(path:string):Promise<boolean>{try{await access(path);return true;}catch{return false;}}
async function json(path:string):Promise<Record<string,unknown>>{try{return object(JSON.parse(await readFile(path,'utf8')));}catch(error){if(object(error).code==='ENOENT')return {};throw error;}}
async function save(path:string,value:unknown):Promise<void>{await mkdir(dirname(path),{recursive:true});await writeFile(path,JSON.stringify(value,null,2)+'\n');}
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
/** Only verified installer files establish tool names; package files establish exact paths. */
export function installedSkills(agentType:string,home=homedir()):ReadonlySet<string>{
 const owned=new Set<string>();const profile=profiles.find(profile=>profile.id===agentType);
 if(!profile)return owned;
 let manifest:Record<string,unknown>={};
 try{manifest=object(JSON.parse(readFileSync(manifestPath(profile,home),'utf8')));}catch(error){if(object(error).code!=='ENOENT')throw error;}
 const files=[...(Array.isArray(manifest.skillFiles)?manifest.skillFiles:[]),...(Array.isArray(manifest.files)?manifest.files:[])];
 if(typeof manifest.skillFile==='string')files.push({path:manifest.skillFile,hash:manifest.skillHash});
 if(manifest.installed!==false)for(const value of files){
  const file=object(value);
  if(typeof file.path!=='string'||!isAbsolute(file.path)||basename(file.path)!=='SKILL.md'||typeof file.hash!=='string')continue;
  try{
   if(digest(readFileSync(file.path,'utf8'))!==file.hash)continue;
   owned.add(resolve(file.path));owned.add(realpathSync(file.path));owned.add(basename(dirname(file.path)));
  }catch(error){if(object(error).code!=='ENOENT')throw error;}
 }
 const root=fileURLToPath(new URL('../../skills/',import.meta.url));
 for(const entry of readdirSync(root,{withFileTypes:true})){
  if(!entry.isDirectory())continue;
  const path=join(root,entry.name,'SKILL.md');
  try{owned.add(realpathSync(path));owned.add(resolve(path));}catch(error){if(object(error).code!=='ENOENT')throw error;}
 }
 return owned;
}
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
  const handler={type:'command',command,timeout:profile.sessionStartBlocking&&event==='SessionStart'?20:10};
  if(profile.id==='cursor-cli')return [event,{command}];
  if(profile.id==='copilot-cli')return [event,{type:'command',exec:executable,args:[entry,event],timeoutSec:10}];
  if(profile.id==='zcode')return [event,{hooks:[{type:'process',command:executable,args:[entry,event],timeoutMs:10000}]}];
  if(profile.id==='antigravity-cli'&&!event.includes('ToolUse'))return [event,handler];
  return [event,{hooks:[handler]}];
 }));
}
function kimiBlock(entries:Record<string,unknown>):string{
 return `# ${marker}:start\n`+Object.entries(entries).map(([event,value])=>{
  const command=String(object((object(value).hooks as unknown[])[0]).command);
  return `[[hooks]]\nevent = ${JSON.stringify(event)}\ncommand = ${JSON.stringify(command)}\ntimeout = 10\n`;
 }).join('\n')+`# ${marker}:end\n`;
}
function stripKimi(text:string):string{return text.replace(new RegExp(`(?:\\n)?# ${marker}:start\\n[\\s\\S]*?# ${marker}:end\\n?`,'g'),'');}
async function prepareSkills(profile:AdapterProfile,options:Options,previous:Record<string,unknown>):Promise<Array<{path:string;text:string}>>{
 const root=skillRoot(previous,targetPath(profile,profile.skillPath,options));
 const writes:Array<{path:string;text:string}>=[];
 for(const [sourceName,installedName] of [['project-memory',marker],['create-project-space','memos-create-project-space'],['bind-project-space','memos-bind-project-space'],['list-project-spaces','memos-list-project-spaces'],['unbind-project-space','memos-unbind-project-space']]){
  const source=fileURLToPath(new URL(`../../skills/${sourceName}/`,import.meta.url));
  const directory=join(root,installedName!);
  for(const relative of ['SKILL.md','references/cli-contract.md']){
   let text=await readFile(join(source,relative),'utf8');
   if(relative==='SKILL.md'&&['project-memory','create-project-space'].includes(sourceName!)&&['cursor-cli','grok-build'].includes(profile.id)){
    text+=sourceName==='project-memory'
     ? "\n## Host-provided search identity\n\nUse the command below on this host. Before the Shell tool executes, the adapter supplies the current session and user-turn variables through the host's native preToolUse input rewriting. These values come from the local service, not from historical identifiers, directories, or shared files. Do not replace them with literal IDs from an earlier turn.\n\n```sh\nmemos-pm search --session-id \"$MEMOS_PM_SESSION_ID\" --conversation-id \"$MEMOS_PM_CONVERSATION_ID\" --query \"a specific question\"\n```\n"
     : "\n## Host-provided creation identity\n\nUse the command below on this host. The adapter supplies the current-turn variable before Shell execution, including for an unbound project. Do not set this variable yourself or replace it with a historical identifier.\n\n```sh\nmemos-pm create --context \"$MEMOS_PM_CREATE_CONTEXT\" --name \"<user-confirmed name>\" --domain \"<user-confirmed domain>\"\n```\n";
   }
   writes.push({path:join(directory,relative),text});
  }
 }
 return writes;
}

async function prepareAdapter(id:string,options:Options):Promise<InstallPlan>{
 const profile=getProfile(id);const home=options.home??homedir();const cwd=options.cwd??process.cwd();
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
 return {id,path,previous,manifest:{...manifest},writes,configs,instructions:[...(profile.limitations??[]),'请新建 Agent 会话或重新加载接入配置。如果宿主提示权限确认，请核对 MemOS 接入项并按提示授权。']};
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
 const profile=getProfile(id);const home=options.home??homedir();const cwd=options.cwd??process.cwd();
 if(profile.kind!=='hook'){const {uninstallNative}=await import('./_shared/native-install.ts');return uninstallNative(profile,{home,cwd,dshHome:options.dshHome??(options.home?undefined:process.env.DSH_HOME)});}
 const path=manifestPath(profile,home);const manifest=await json(path);const files:string[]=[];
 if(typeof manifest.configPath==='string'&&await exists(manifest.configPath)){
  const configPath=manifest.configPath;
  if(id==='kimi-code')await writeFile(configPath,stripKimi(await readFile(configPath,'utf8')));
  else{
   const config=await json(configPath);const map=eventMap(config,id,false);
   for(const[event,entry]of Object.entries(object(manifest.entries))){
    if(Array.isArray(map[event])){map[event]=(map[event] as unknown[]).filter(value=>JSON.stringify(value)!==JSON.stringify(entry));if(!(map[event] as unknown[]).length)delete map[event];}
   }
   if(id==='antigravity-cli'&&!Object.keys(map).length)delete config[marker];
   if(id==='zcode'&&object(config.hooks).enabled===true){if(Object.hasOwn(manifest,'previousEnabled'))object(config.hooks).enabled=manifest.previousEnabled;else delete object(config.hooks).enabled;}
   await save(configPath,config);
  }
  files.push(configPath);
 }
 const skills=Array.isArray(manifest.skillFiles)?manifest.skillFiles.map(object)
  : typeof manifest.skillFile==='string'?[{path:manifest.skillFile,hash:manifest.skillHash}]:[];
 // Codex and dcode share official Skill roots; leave files while another profile owns them.
 const others=await Promise.all(profiles.filter(p=>p.id!==id).map(p=>json(manifestPath(p,home))));
 for(const skill of skills){
  if(typeof skill.path!=='string'||!await exists(skill.path)||digest(await readFile(skill.path,'utf8'))!==skill.hash)continue;
  const shared=others.some(other=>other.skillFile===skill.path
   || [other.skillFiles,other.files].some(list=>Array.isArray(list)&&list.some(file=>object(file).path===skill.path)));
  if(!shared){await rm(skill.path);files.push(skill.path);}
 }
 await rm(path,{force:true});return {installed:false,files,instructions:[]};
}

export async function adapterInstalled(profile:AdapterProfile,options:Options={}):Promise<boolean>{
 if(profile.id==='deepseek-harness'||profile.id==='doubao-work')return (await import('./_shared/native-install.ts')).isNativeInstalled(profile,{home:options.home??homedir(),cwd:options.cwd??process.cwd(),dshHome:options.dshHome??(options.home?undefined:process.env.DSH_HOME)});
 const manifest=await json(manifestPath(profile,options.home??homedir()));
 return Object.keys(manifest).length>0&&manifest.installed!==false;
}
/** Project discovery needs installation metadata, not host process/version probes. */
export async function listInstalledAgents(options:Options={}):Promise<Array<AdapterProfile&{installed:true}>>{
 const installed=await Promise.all(profiles.map(profile=>adapterInstalled(profile,options)));
 return profiles.filter((_,index)=>installed[index]).map(profile=>({...profile,installed:true}));
}
export async function listAgents():Promise<Array<AdapterProfile&{route:string;detected:boolean;version:string|null;installed:boolean;support:string}>>{
 return Promise.all(profiles.map(async profile=>{
  let version:string|null=null;let detected=false;
  if(profile.id!=='doubao-work')try{const result=await run(profile.command,['--version'],{timeout:2500,maxBuffer:8192});detected=true;version=(result.stdout||result.stderr).trim().split('\n')[0]??null;}catch{/* Not installed or no version probe supported. */}
  if(!detected&&process.platform==='darwin'&&['workbuddy','doubao-work'].includes(profile.id)){
   const bundle=profile.id==='doubao-work'?'DoubaoWork':'WorkBuddy';
   try{const output=await run('plutil',['-extract','CFBundleShortVersionString','raw',`/Applications/${bundle}.app/Contents/Info.plist`]);version=output.stdout.trim();detected=!!version;}catch{/* Desktop absent. */}
  }
  const installed=await adapterInstalled(profile);
  const matched=version!==null&&profile.versions.some(candidate=>version!.split(/\s+/).includes(candidate)||version!.split(/\s+/).includes(`v${candidate}`));
  return {...profile,route:profile.kind,detected,version,installed,support:!detected?'not-detected':matched?'version-matched':'unverified'};
 }));
}
