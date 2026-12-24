import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { packageModule } from '../../runtime/paths.ts';
import { digest, readText, type InstallPlan } from '../_shared/install-files.ts';
import { object } from '../_shared/transcript.ts';
import { workBuddyRequirement } from './profile.ts';
import { workbuddyModule } from './native.ts';

export async function prepareWorkbuddyNative(plan:InstallPlan,executable:string){
 const settings=plan.configs.find(file=>file.path===plan.manifest?.configPath)!;
 const directory=dirname(settings.path),root=join(directory,'plugins','memos-project-memory');
 const path=join(directory,'plugins','installed_plugins.json'),before=await readText(path),registry=before===null?{version:2,plugins:{}}:JSON.parse(before);
 if(!registry||typeof registry!=='object'||Array.isArray(registry)||registry.plugins!==undefined&&(!registry.plugins||typeof registry.plugins!=='object'||Array.isArray(registry.plugins)))throw new Error('Invalid WorkBuddy plugin registry');
 registry.plugins??={};const key='memos-project-memory@local',previous=object(plan.previous.workbuddyPlugin);
 if(registry.plugins[key]!==undefined&&JSON.stringify(registry.plugins[key])!==JSON.stringify(previous.entry))throw new Error('WorkBuddy MemOS plugin registration is not owned or was modified');
 const config=JSON.parse(settings.text);config.enabledPlugins??={};
 if(!config.enabledPlugins||typeof config.enabledPlugins!=='object'||Array.isArray(config.enabledPlugins))throw new Error('Invalid WorkBuddy enabled plugins');
 const previousEnabled=Object.keys(previous).length?previous.previousEnabled:config.enabledPlugins[key];
 config.enabledPlugins[key]=true;settings.text=JSON.stringify(config,null,2)+'\n';
 const entry=previous.entry??[{scope:'user',installPath:root,version:'1.0.0',installedAt:plan.manifest!.installedAt,lastUpdated:plan.manifest!.installedAt}];
 registry.plugins[key]=entry;plan.configs.push({path,before,text:JSON.stringify(registry,null,2)+'\n'});
 const files=[
  {path:join(root,'.codebuddy-plugin','plugin.json'),text:JSON.stringify({name:'memos-project-memory',version:'1.0.0',description:`MemOS native business commands. ${workBuddyRequirement}`})+'\n'},
  {path:join(root,'hooks','hooks.json'),text:JSON.stringify({modules:['./index.js']})+'\n'},
  {path:join(root,'hooks','index.js'),text:workbuddyModule(executable,fileURLToPath(packageModule('adapters/workbuddy/native')))},
 ];
 plan.writes.push(...files);plan.manifest!.files=[...(plan.manifest!.files as unknown[]??[]),...files.map(file=>({path:file.path,hash:digest(file.text)}))];
 plan.manifest!.workbuddyPlugin={path,key,entry,...previousEnabled!==undefined?{previousEnabled}:{}};
}

export async function removeWorkbuddyNative(plan:InstallPlan){
 const owned=object(plan.previous.workbuddyPlugin);if(typeof owned.path!=='string'||typeof owned.key!=='string')return;
 const before=await readText(owned.path);
 if(before!==null){
  const registry=JSON.parse(before);
  if(registry.plugins?.[owned.key]!==undefined&&JSON.stringify(registry.plugins[owned.key])!==JSON.stringify(owned.entry))throw new Error('WorkBuddy MemOS plugin registration was modified');
  if(registry.plugins)delete registry.plugins[owned.key];
  plan.configs.push({path:owned.path,before,text:JSON.stringify(registry,null,2)+'\n'});
 }
 const settings=plan.configs.find(file=>file.path===plan.previous.configPath);
 if(settings){const config=JSON.parse(settings.text);if(config.enabledPlugins?.[owned.key]===true){if(Object.hasOwn(owned,'previousEnabled'))config.enabledPlugins[owned.key]=owned.previousEnabled;else delete config.enabledPlugins[owned.key];}settings.text=JSON.stringify(config,null,2)+'\n';}
}
