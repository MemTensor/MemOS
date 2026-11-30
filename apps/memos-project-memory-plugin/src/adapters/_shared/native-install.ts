import { readFile, rm } from 'node:fs/promises';
import { basename, dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { hookNodeExecutable } from '../installer.ts';
import type { AdapterProfile } from '../types.ts';
import {prepareDshConfig,removeDshConfig,hasDshConfig,type DshConfig} from '../deepseek-harness/config.ts';
import { readText as read, ownedFiles, skillRoot, digest as hash, type InstallPlan } from './install-files.ts';
interface Options {home:string;cwd:string;dshHome?:string}
interface Result {installed:boolean;files:string[];instructions:string[]}
type Manifest = {installed:boolean;files:Array<{path:string;hash:string}>;dshConfig?:DshConfig};
const manifestPath=(p:AdapterProfile,o:Options)=>join(o.home,'.memos-project-memory','adapters',`${p.id}.json`);
const directories:Record<string,string>={
 'opencode-v1':'.config/opencode/plugins','opencode-v2':'.config/opencode/plugins','kilo-cli':'.config/kilo/plugin','cline-cli':'.cline/plugins','pi':'.pi/agent/extensions',
 'deepseek-harness':'.memos-project-memory/deepseek-harness',
};
async function doubaoSkill(root:string,suffix:string){
 const entry=fileURLToPath(new URL(`../doubao-work/skill-runner.${suffix}`,import.meta.url));
 const quote=(value:string)=>"'" + value.replaceAll("'", "'\\''") + "'";
 const command=`${quote(await hookNodeExecutable())} ${quote(entry)}`;
 const template=await readFile(new URL('../../../skills/doubao-project-memory/SKILL.md',import.meta.url),'utf8');
 return {path:join(root,'memos-doubao-project-memory/SKILL.md'),text:template.replace('{{command}}',()=>command)};
}
async function extensionFiles(profile:AdapterProfile,options:Options,suffix:string,dshHome:string,previous:Record<string,unknown>){
 const entry=new URL(`../${profile.id}/extension/index.${suffix}`,import.meta.url).href;
 const wrapperDirectories=new Set(ownedFiles(previous).filter(file=>/^memos-project-memory\.(?:ts|js)$/.test(basename(file.path))).map(file=>dirname(file.path)));
 if(wrapperDirectories.size>1)throw new Error(`Ambiguous installed extension directories for ${profile.id}`);
 const wrapper=join(wrapperDirectories.values().next().value??join(options.home,directories[profile.id]!),`memos-project-memory.${profile.id==='cline-cli'?'ts':suffix}`);
 const text=profile.id==='deepseek-harness'?`export {name,inject,apply} from ${JSON.stringify(entry)};\n`:`export {default} from ${JSON.stringify(entry)};\n`;
 const root=skillRoot(previous,profile.id==='deepseek-harness'?join(dshHome,'skills'):join(options.home,profile.skillPath));
 const writes=[{path:wrapper,text}];
 for(const [sourceName,installedName] of [['project-memory','memos-project-memory'],['create-project-space','memos-create-project-space'],['bind-project-space','memos-bind-project-space'],['list-project-spaces','memos-list-project-spaces'],['unbind-project-space','memos-unbind-project-space']]){
  for(const relative of ['SKILL.md','references/cli-contract.md']){
   const content=await readFile(fileURLToPath(new URL(`../../../skills/${sourceName}/${relative}`,import.meta.url)),'utf8');
   writes.push({path:join(root,installedName!,relative),text:content});
  }
 }
 return writes;
}
export async function prepareNative(profile:AdapterProfile,options:Options):Promise<InstallPlan>{
 if(profile.id==='prime-agent')return (await import('../prime-agent/install.ts')).preparePrime(options);
 const suffix=import.meta.url.endsWith('.ts')?'ts':'js';
 const path=manifestPath(profile,options);
 const previousText=await read(path);const previous:Manifest=previousText?JSON.parse(previousText):{installed:false,files:[]};
 if(profile.id.startsWith('opencode-')){
  const other=profile.id==='opencode-v1'?'opencode-v2':'opencode-v1';
  const text=await read(join(options.home,'.memos-project-memory','adapters',`${other}.json`));
  if(text&&JSON.parse(text).installed!==false)throw new Error('Uninstall the other OpenCode version profile first');
 }
 const dshHome=previous.dshConfig?dirname(previous.dshConfig.path):options.dshHome??join(options.home,'.dsh');
 const writes=profile.id==='doubao-work'
  ? [await doubaoSkill(skillRoot(previous,join(options.home,profile.skillPath)),suffix)]
  : await extensionFiles(profile,options,suffix,dshHome,previous);
 const instructions=[...(profile.limitations??[]),'请重新启动 Agent，使 MemOS 接入和项目记忆 Skill 生效。'];
 const manifest:Manifest={installed:true,files:writes.map(item=>({path:item.path,hash:hash(item.text)}))};
 const configs:InstallPlan['configs']=[];
 if(profile.id==='deepseek-harness'){
  const prepared=await prepareDshConfig(dshHome,writes[0]!.path,previous.dshConfig);
  manifest.dshConfig=prepared.config;configs.push(prepared.write);
  instructions.push('接入配置已保存，按原来的方式重新启动 DSH 即可生效。');
 }
 return {id:profile.id,path,previous,manifest,writes,configs,instructions};
}
export async function uninstallNative(profile:AdapterProfile,options:Options):Promise<Result>{
 const path=manifestPath(profile,options),text=await read(path);if(!text)return {installed:false,files:[],instructions:[]};
 const manifest=JSON.parse(text) as Manifest;const removed:string[]=[];
 if(manifest.dshConfig){await removeDshConfig(manifest.dshConfig);removed.push(manifest.dshConfig.path);}
 for(const file of manifest.files){const current=await read(file.path);if(current!==null&&hash(current)===file.hash){await rm(file.path);removed.push(file.path);}}
 await rm(path);return {installed:false,files:removed,instructions:profile.id==='deepseek-harness'?['请重新启动 DSH，使卸载生效。']:[]};
}

export async function isNativeInstalled(profile:AdapterProfile,options:Options):Promise<boolean>{
 const text=await read(manifestPath(profile,options));if(!text)return false;
 const manifest=JSON.parse(text) as Manifest;
 if(!manifest.installed||!manifest.files?.length)return false;
 if(profile.id==='deepseek-harness'&&(!manifest.dshConfig||!await hasDshConfig(manifest.dshConfig,dirname(manifest.dshConfig.path))))return false;
 for(const file of manifest.files){const content=await read(file.path);if(content===null||hash(content)!==file.hash)return false;}
 return true;
}
