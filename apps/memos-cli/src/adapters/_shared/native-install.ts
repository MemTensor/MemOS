import { openCodePaths } from '../opencode/paths.ts';
import { packageModule } from '../../runtime/paths.ts';
import { basename, dirname, join } from 'node:path';
import { skillBundle } from './skill-bundle.ts';
import type { AdapterProfile } from '../types.ts';
import {prepareDshConfig,hasDshConfig,type DshConfig} from '../deepseek-harness/config.ts';
import { readText as read, ownedFiles, skillRoot, digest as hash, type InstallPlan } from './install-files.ts';
interface Options {home:string;cwd:string;dshHome?:string;executable?:string}
type Manifest = {installed:boolean;files:Array<{path:string;hash:string}>;database?:string;dshConfig?:DshConfig};
const manifestPath=(p:AdapterProfile,o:Pick<Options,'home'>)=>join(o.home,'.memos-project-memory','adapters',`${p.id}.json`);
const directories:Record<string,string>={
 'kilo-cli':'.config/kilo/plugin','cline-cli':'.cline/plugins','pi':'.pi/agent/extensions',
 'deepseek-harness':'.memos-project-memory/deepseek-harness',
};
async function extensionFiles(profile:AdapterProfile,options:Options,suffix:string,configRoot:string,previous:Record<string,unknown>){
 const entry=packageModule(`adapters/${profile.id}/extension/index`).href;
 const wrapperDirectories=new Set(ownedFiles(previous).filter(file=>/^memos-project-memory\.(?:ts|js)$/.test(basename(file.path))).map(file=>dirname(file.path)));
 if(wrapperDirectories.size>1)throw new Error(`Ambiguous installed extension directories for ${profile.id}`);
 const wrapper=join(wrapperDirectories.values().next().value??(profile.command==='opencode'?join(configRoot,'plugins'):join(options.home,directories[profile.id]!)),`memos-project-memory.${profile.id==='cline-cli'?'ts':suffix}`);
 const mcp=packageModule('adapters/_shared/native-mcp').href,node=JSON.stringify(options.executable??process.execPath);
 const guard=profile.command==='opencode'?`import {ownsOpenCodeRuntime} from ${JSON.stringify(packageModule('adapters/opencode/paths').href)};\n`:'';
 const text=profile.id==='pi'?`import {createBashToolDefinition} from '@earendil-works/pi-coding-agent';\nimport extension from ${JSON.stringify(entry)};\nexport default pi => extension(pi,undefined,createBashToolDefinition);\n`:profile.id==='opencode-v2'?`${guard}import {createPlugin} from ${JSON.stringify(entry)};\nimport {createNativeMcp} from ${JSON.stringify(mcp)};\nexport default ownsOpenCodeRuntime('opencode-v2',import.meta.url)?createPlugin(undefined,createNativeMcp('opencode-v2',undefined,${node})):{id:'memos-project-memory',async setup(){}};\n`:profile.id==='opencode-v1'?`${guard}import {createHooks} from ${JSON.stringify(entry)};\nimport {createNativeMcp} from ${JSON.stringify(mcp)};\nexport default async input => { if(!ownsOpenCodeRuntime('opencode-v1',import.meta.url))return {}; const sdk='@opencode-ai/plugin'; const {tool}=await import(sdk); return createHooks(input,undefined,'opencode-v1',{schema:tool.schema,mcp:createNativeMcp('opencode-v1',undefined,${node})}); };\n`:profile.id==='deepseek-harness'?`export {name,inject,apply} from ${JSON.stringify(entry)};\n`:`export {default} from ${JSON.stringify(entry)};\n`;
 const root=skillRoot(previous,profile.id==='deepseek-harness'||profile.command==='opencode'?join(configRoot,'skills'):join(options.home,profile.skillPath));
 return [{path:wrapper,text},...await skillBundle(root)];
}
export async function prepareNative(profile:AdapterProfile,options:Options):Promise<InstallPlan>{
 if(profile.id==='prime-agent')return (await import('../prime-agent/install.ts')).preparePrime(options);
 const suffix=import.meta.url.endsWith('.ts')?'ts':'js';
 const path=manifestPath(profile,options);
 const previousText=await read(path);const previous:Manifest=previousText?JSON.parse(previousText):{installed:false,files:[]};
 const openCode=profile.command==='opencode'?openCodePaths(profile.id,options.home):undefined;
 const dshHome=previous.dshConfig?dirname(previous.dshConfig.path):options.dshHome??join(options.home,'.dsh');
 const writes=profile.kind==='native-skill'
  ? await skillBundle(skillRoot(previous,join(options.home,profile.skillPath)))
  : await extensionFiles(profile,options,suffix,openCode?.config??dshHome,previous);
 if(profile.id==='doubao-work') (await import('../doubao-work/install.ts')).prepareDoubaoSkills(writes,options.executable??process.execPath);
 const instructions=[...(profile.limitations??[]),'Restart the Agent to load the MemOS integration and project memory Skills.'];
 const manifest:Manifest={installed:true,files:writes.map(item=>({path:item.path,hash:hash(item.text)}))};
 if(openCode)manifest.database=openCode.database;
 const configs:InstallPlan['configs']=[];
 if(profile.id==='deepseek-harness'){
  const prepared=await prepareDshConfig(dshHome,writes[0]!.path,previous.dshConfig);
  manifest.dshConfig=prepared.config;configs.push(prepared.write);
  instructions.push('Integration settings are saved; restart DSH as usual to load them.');
 }
 return {id:profile.id,path,previous,manifest,writes,configs,instructions};
}
export async function isNativeInstalled(profile:AdapterProfile,options:Pick<Options,'home'>):Promise<boolean>{
 const text=await read(manifestPath(profile,options));if(!text)return false;
 const manifest=JSON.parse(text) as Manifest;
 if(!manifest.installed||!manifest.files?.length)return false;
 if(profile.id==='deepseek-harness'&&(!manifest.dshConfig||!await hasDshConfig(manifest.dshConfig,dirname(manifest.dshConfig.path))))return false;
 for(const file of manifest.files){const content=await read(file.path);if(content===null||hash(content)!==file.hash)return false;}
 return true;
}
