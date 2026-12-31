import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { join, relative } from 'node:path';
import { tmpdir } from 'node:os';
import { nativeMemos } from '../../src/adapters/_shared/native-memos-tool.ts';
import type { Request } from '../../src/cli/run.ts';

test('native tools require absolute input files while standalone CLI parsing remains separate', async t => {
 const directory=await mkdtemp(join(tmpdir(),'memos-native-input-'));t.after(()=>rm(directory,{recursive:true,force:true}));
 const path=join(directory,'material.json');await writeFile(path,JSON.stringify({messages:[{role:'user',content:'expected material'}]}));
 const correction=join(directory,'correction.json');await writeFile(correction,JSON.stringify({content:'corrected material',reason:'fixture reason'}));
 const calls:Array<{path:string;body:any}>=[];
 const request:Request=async<T>(path:string,body:any)=>{calls.push({path,body});return(path==='/api/bind-context'?{context:body.context}:{ok:true,status:'ACCEPTED',data:{deliveries:[]},error:null})as T;};
 for(const args of [['add','--input',relative(process.cwd(),path)],['correct','--memory-id','source','--input',relative(process.cwd(),correction)],
  ['--format','json','add','--input',relative(process.cwd(),path)],['--format','text','correct','--memory-id','source','--input',relative(process.cwd(),correction)]]){
  const result=await nativeMemos(args,'token',request);assert.equal(result.status,'INVALID_INPUT');assert.match(result.error!.message,/absolute/);
 }
 assert.equal(calls.length,0);
 assert.equal((await nativeMemos(['add','--input',path],'token',request)).status,'ACCEPTED');
 assert.equal(calls.at(-1)!.body.input.messages[0].content,'expected material');
 assert.equal((await nativeMemos(['correct','--memory-id','source','--input',correction],'token',request)).status,'ACCEPTED');
 assert.match(calls.at(-1)!.body.input.messages[0].content,/corrected material/);
});
