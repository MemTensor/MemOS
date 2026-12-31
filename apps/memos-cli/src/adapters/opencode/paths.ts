import { lstatSync, readFileSync, realpathSync, statSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { homedir } from 'node:os';
import { basename, dirname, isAbsolute, join, resolve } from 'node:path';

// Both hosts use the same defaults. Pin the selected database at install time
// so that service restarts under a different XDG environment cannot switch it.
function installed(home:string,id:string) {
 try {
  const manifest=JSON.parse(readFileSync(join(home,'.memos-project-memory','adapters',id+'.json'),'utf8'));
  if(manifest.installed!==false)return manifest;
 } catch(error) { if((error as NodeJS.ErrnoException).code!=='ENOENT')throw error; }
}

function canonical(path:string):string {
 try { return realpathSync(path); }
 catch(error) {
  if((error as NodeJS.ErrnoException).code!=='ENOENT'||dirname(path)===path)throw error;
  if(lstatSync(path,{throwIfNoEntry:false})?.isSymbolicLink())throw error;
  return join(canonical(dirname(path)),basename(path));
 }
}

function aliases(a:string,b:string) {
 if(canonical(a)===canonical(b))return true;
 try {
  const left=statSync(a),right=statSync(b);
  return left.dev===right.dev&&left.ino===right.ino;
 } catch(error) { if((error as NodeJS.ErrnoException).code!=='ENOENT')throw error;return false; }
}

function roots(home:string,manifest?:{files?:Array<{path:string}>;database?:string}) {
 const wrapper=manifest?.files?.find(f=>/[/\\]plugins[/\\]memos-project-memory\.(js|ts)$/.test(f.path));
 const env=manifest?{}:process.env;
 const config=wrapper?dirname(dirname(wrapper.path)):join(env.XDG_CONFIG_HOME||join(home,'.config'),'opencode');
 const data=join(env.XDG_DATA_HOME||join(home,'.local/share'),'opencode');
 const database=manifest?.database??resolve(data,env.OPENCODE_DB||'opencode.db');
 if(!isAbsolute(database)||!isAbsolute(data)||env.OPENCODE_DB===':memory:'||env.OPENCODE_DB?.includes('://')||!isAbsolute(config))throw new Error('OpenCode requires a persistent database and absolute configuration path');
 return {config,database};
}

export function openCodePaths(id:string,home:string) {
 const own=roots(home,installed(home,id));
 const other=installed(home,id==='opencode-v1'?'opencode-v2':'opencode-v1');
 if(other) {
  const peer=roots(home,other);
  if(aliases(own.database,peer.database)||['','plugins','skills','opencode.json','opencode.jsonc'].some(name=>aliases(join(own.config,name),join(peer.config,name))))
   throw new Error('Use separate configuration and database paths for the other OpenCode version');
 }
 return own;
}

export function openCodeDatabasePath(agentType:string,options:{home?:string}):string|undefined {
 if(agentType!=='opencode-v1'&&agentType!=='opencode-v2')return;
 try {return openCodePaths(agentType,options.home??homedir()).database;} catch {return;}
}

// A copied wrapper or a later change of XDG/OPENCODE_DB must not silently
// redirect live events into the installation that owns the old paths.
export function ownsOpenCodeRuntime(id:string,url:string) {
 try {
  const home=homedir(),manifest=installed(home,id);
  if(!manifest?.files?.some((file:{path:string})=>file.path===fileURLToPath(url)))return false;
  const current=roots(home),owned=openCodePaths(id,home);
  return aliases(owned.config,current.config)&&aliases(owned.database,current.database);
 } catch {return false;}
}
