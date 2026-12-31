import { execFile } from 'node:child_process';
import { access, realpath } from 'node:fs/promises';
import { delimiter, join } from 'node:path';
import { promisify } from 'node:util';

// A command name is only a candidate. Route by the binary's reported major.
export async function openCodeHosts() {
 const hosts=new Map<string,{command:string;version:string}>();
 const seen=new Set<string>();
 for(const name of ['opencode','opencode-v1','opencode-v2']){
  for(const dir of (process.env.PATH??'').split(delimiter)){
   if(!dir)continue;
   const path=join(dir,name);
   try {await access(path,1);}catch{continue;}
   try {
    const command=await realpath(path);
    if(seen.has(command))break;
    seen.add(command);
    const output=await promisify(execFile)(path,['--version'],{timeout:2500,maxBuffer:8192});
    const version=(output.stdout||output.stderr).trim().split('\n')[0]!;
    const major=version.match(/(?:^|\s)v?([12])\.\d+\.\d+(?:\b|-)/)?.[1];
    if(major&&!hosts.has('opencode-v'+major))hosts.set('opencode-v'+major,{command,version});
   }catch{/* A missing or unverifiable version cannot select either adapter. */}
   break;
  }
 }
 return hosts;
}
