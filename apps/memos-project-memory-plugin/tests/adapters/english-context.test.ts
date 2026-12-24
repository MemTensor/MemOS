import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile, mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { once } from 'node:events';
import ts from 'typescript';
import { normalizeCodexContent } from '../../src/adapters/codex-cli/content-normalizer.ts';
import { responseData, validateResponse } from '../../src/cloud/protocol.ts';
import { projectContext } from '../../src/cli/context.ts';
import { searchPrimeMemory } from '../../src/adapters/prime-agent/skill.ts';
import { PluginService } from '../../src/server/service.ts';
import { createLocalServer } from '../../src/server/http.ts';

const han=/\p{Script=Han}/u;
// Scope this guard to plugin-authored, model-visible text, not arbitrary
// Chinese data, host delimiters, product names, or background diagnostics.
const visibleModules=[
 'adapters/_shared/install-files.ts','adapters/_shared/deadline.ts',
 'adapters/prime-agent/install.ts','adapters/prime-agent/skill.ts','adapters/prime-agent/sessions.ts',
 'adapters/doubao-work/identity.ts','adapters/codex-cli/authorization.ts','adapters/codex-cli/content-normalizer.ts','adapters/codex-cli/rollout.ts',
 'storage/create-contexts.ts','cloud/protocol.ts','cloud/client.ts','cloud/upload-capacity.ts',
 'config/config.ts','config/cloud-cli.ts','storage/memory-scopes.ts','storage/capture-capacity.ts','server/http.ts','server/memory-browser.ts','runtime/deploy.ts',
];
const unchangedRecallLabels=new Set(['个人记忆\n','项目记忆\n']);

test('model-visible fixed literals are English while retrieval labels remain untouched',async()=>{
 const failures:string[]=[];
 for(const path of visibleModules){
  const file=ts.createSourceFile(path,await readFile(new URL(`../../src/${path}`,import.meta.url),'utf8'),ts.ScriptTarget.Latest,true);
  const visit=(node:ts.Node)=>{
   if((ts.isStringLiteralLike(node)||ts.isTemplateHead(node)||ts.isTemplateMiddle(node)||ts.isTemplateTail(node))
    &&han.test(node.text)&&!(path==='cloud/protocol.ts'&&unchangedRecallLabels.has(node.text)))
    failures.push(`${path}:${file.getLineAndCharacterOfPosition(node.getStart(file)).line+1}: ${node.text}`);
   ts.forEachChild(node,visit);
  };
  visit(file);
 }
 assert.deepEqual(failures,[]);
});

test('foreground shared errors are English without requiring translation of background diagnostics',async()=>{
 const background=new Map([
  ['storage/store.ts',new Set(['旧项目概览缺少主题列表'])],
  ['server/service.ts',new Set(['云端概览缺少主题列表','上传缺少接收确认或task_id','会话所属项目与上传目标不一致，保留原快照'])],
 ]);
 const failures:string[]=[];
 for(const [path,excluded] of background){
  const file=ts.createSourceFile(path,await readFile(new URL(`../../src/${path}`,import.meta.url),'utf8'),ts.ScriptTarget.Latest,true);
  const visit=(node:ts.Node)=>{
   if(ts.isNewExpression(node)&&node.expression.getText(file)==='Error'){
    const first=node.arguments?.[0];
    if(first&&ts.isStringLiteralLike(first)&&han.test(first.text)&&!excluded.has(first.text))failures.push(`${path}: ${first.text}`);
   }
   ts.forEachChild(node,visit);
  };
  visit(file);
 }
 assert.deepEqual(failures,[]);
});

test('host identity and protocol failures are English without exposing supplied identities',async()=>{
 const fail=()=>{throw new Error('must not make a request');};
 const identity=await projectContext(fail,{MCP_VM_CONVERSATION_ID:'private',DOUBAO_OFFICE_ANSWER_MESSAGE_ID:'private-answer'});
 assert.ok('error' in identity);
 assert.doesNotMatch(identity.error,han);
 assert.doesNotMatch(identity.error,/private/);
 await assert.rejects(searchPrimeMemory('',{},fail),error=>error instanceof Error&&!han.test(error.message));
 assert.throws(()=>validateResponse('create/space',{},{}),error=>error instanceof Error&&!han.test(error.message));
});

test('normalization translates plugin labels and retains original Chinese user material',()=>{
 const original='中文材料与用户偏好：保持原文';
 const content='# MCP app context:\n'+original+'\n## My request:\n请核对材料';
 const result=normalizeCodexContent({role:'user',content});
 assert.ok(JSON.stringify(result).includes(original));
 assert.match(JSON.stringify(result),/App reference context/);
});

test('combined Chinese and English retrieval content keeps its original labels, body and source IDs',()=>{
 const groups:Record<string,unknown[]>=Object.fromEntries(['topics','decisions','experiences','timelines','episodes','messages'].map(key=>[key,[]]));
 groups.decisions=[{content:'项目原文 unchanged',id:'project-id',sources:[{conversation_id:'source-id'}]}];
 const content=responseData('search/memory',{
  memory_detail_list:[{content:'中文偏好，keep original',memory_id:'personal-id'}],project_detail_list:groups,
 });
 assert.equal(content.content,'个人记忆\nMemories (1)\n- [personal memory_id="personal-id"] 中文偏好，keep original\n\n项目记忆\nDecisions (1)\n- [decisions id="project-id"] 项目原文 unchanged\n  来源 conversation_id="source-id"');
});

test('HTTP validation errors return English without changing business status or identity handling',async t=>{
 const directory=await mkdtemp(join(tmpdir(),'memos-english-errors-'));
 const service=new PluginService(directory,{home:directory,codexRoots:[]});
 const server=createLocalServer(service);
 t.after(async()=>{
  server.closeAllConnections();
  await new Promise<void>(done=>server.close(()=>done()));
  service.close();
  await rm(directory,{recursive:true,force:true});
 });
 server.listen(0,'127.0.0.1');await once(server,'listening');
 const address=server.address();assert.ok(address&&typeof address!=='string');
 for(const [path,body] of [
  ['/api/create-context',{}],
  ['/api/personal-memory',{command:'search',input:{query:'中文问题'},context:'private-invalid-context'}],
  ['/api/events',{}],
 ] as const){
  const response:Response=await fetch(`http://127.0.0.1:${address.port}${path}`,{method:'POST',headers:{'Content-Type':'application/json',...(path==='/api/events'?{'x-memos-deadline-at':'invalid'}:{})},body:JSON.stringify(body)});
  const result=await response.json() as any;
  const message=typeof result.error==='string'?result.error:result.error?.message;
  assert.equal(typeof message,'string',path);
  assert.doesNotMatch(message,han,path);
  assert.doesNotMatch(message,/private-invalid-context/);
  if(path==='/api/personal-memory')assert.equal(result.status,'CONTEXT_MISSING');
  else assert.equal(response.status,400);
 }
});
