import assert from 'node:assert/strict';
import { mkdtemp, rm, readFile, readdir, mkdir, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { pathToFileURL } from 'node:url';
import { promisify } from 'node:util';
import { execFile } from 'node:child_process';
const exec=promisify(execFile), root=await mkdtemp(join(tmpdir(),'memos-package-'));
let pid;
try {
 const packed=await exec('npm',['pack','--pack-destination',root,'--json']);
 const pack=JSON.parse(packed.stdout.slice(packed.stdout.indexOf('[')))[0];
 const archive=pack.filename;
 assert.equal(pack.name,'memos-cli');
 assert.equal(archive,`memos-cli-${pack.version}.tgz`);
 assert.deepEqual(pack.files.filter(file=>file.path.startsWith('scripts/')).map(file=>file.path),['scripts/postinstall.mjs']);
 const {current: selectedRelease}=JSON.parse(await readFile('dist/current.json','utf8'));
 const releases=new Set(pack.files.map(file=>file.path.match(/^dist\/releases\/([^/]+)\//)?.[1]).filter(Boolean));
 assert.deepEqual([...releases],[selectedRelease],'The package must contain only the selected release');
 for(const name of ['markdown-it.js','markdown-it.LICENSE'])
  assert.ok(pack.files.some(file=>file.path===`dist/releases/${selectedRelease}/viewer/${name}`),name);
 const skillFiles=pack.files.map(file=>file.path).filter(path=>path.startsWith('skills/'));
 const skillNames=['memos-admin','memos-kb','memos-memory','memos-space'];
 assert.deepEqual([...new Set(skillFiles.map(path=>path.split('/')[1]))].sort(),skillNames);
 assert.equal(skillFiles.filter(path=>path.endsWith('/SKILL.md')).length,4);
 assert.equal(skillFiles.filter(path=>path.includes('/references/')&&path.endsWith('.md')).length,13);
 assert.ok(!pack.files.some(file=>file.path.startsWith('origin skill/')||file.path.startsWith('tmp_skills/')));
 assert.ok(!pack.files.some(file=>file.path.startsWith('docs/')));
 assert.ok(!pack.files.some(file=>file.path==='dist/runtime/repair-codex.js'),'Package must not expose the retired manual history scanner');
 const clean=join(root,'clean');await mkdir(clean);
 await exec('npm',['install','--prefix',clean,'--ignore-scripts','--no-audit','--no-fund',join(root,archive)]);
 const pkg=join(clean,'node_modules','memos-cli');
 const metadata=JSON.parse(await readFile(join(pkg,'package.json'),'utf8'));
 assert.equal(metadata.license,'Apache-2.0');
 assert.match(await readFile(join(pkg,'LICENSE'),'utf8'),/Apache License/);
 const readme=await readFile(join(pkg,'README.md'),'utf8');
 for(const match of readme.matchAll(/\]\(([^)]+)\)/g)){
  const target=match[1].split('#')[0];
  if(target&&!/^[a-z]+:/i.test(target))await readFile(join(pkg,target));
 }

 process.env.MEMOS_PM_DATA_DIR=join(root,'data');process.env.CODEX_HOME=join(root,'codex-home');delete process.env.MEMOS_PM_URL;
 const {ensureService}=await import(pathToFileURL(join(pkg,'dist/adapters/_shared/client.js')));
 const url=await ensureService();pid=JSON.parse(await readFile(join(root,'data/service.json'),'utf8')).pid;
 for(const asset of ['/','/app.js','/view.js','/i18n.js','/style.css','/markdown-it.js'])assert.equal((await fetch(url+asset)).status,200);
 // Exercise the compiled read-only Worker from an installed package, including its relative URL.
 for(const path of ['/api/session-index','/api/overview','/api/sessions?scope=unassigned']){
  const response=await fetch(url+path);assert.equal(response.status,200);
  assert.ok(Array.isArray((await response.json()).sessions));
 }
 // Verify the installed release can start the dedicated Codex reader using its relative child entry.
 const {current}=JSON.parse(await readFile(join(pkg,'dist/current.json'),'utf8'));
 assert.equal(current,selectedRelease,'Installed package must point to the selected release');
 const {CodexSearchReader}=await import(pathToFileURL(join(pkg,'dist/releases',current,'dist/server/codex-search-reader.js')));
 const rollouts=join(root,'rollouts');await mkdir(rollouts);
 await writeFile(join(rollouts,'rollout-thread.jsonl'),[
  {type:'session_meta',payload:{id:'thread',cwd:root,source:'cli'}},
  {type:'event_msg',payload:{type:'task_started',turn_id:'turn'}}
 ].map(event=>JSON.stringify({...event,timestamp:new Date().toISOString()})).join('\n')+'\n');
 const reader=new CodexSearchReader([rollouts],root);
 try {assert.equal((await reader.toolTurn('thread','turn',AbortSignal.timeout(5000)))?.cwd,root);}
 finally {await reader.close();}
 const binDir=join(clean,'node_modules','.bin');
 assert.deepEqual(await readdir(binDir),['memos']);
 assert.deepEqual(metadata.bin,{memos:'dist/cli/index.js'});
 const cli=join(binDir,'memos');
 const cliEnv={...process.env,MEMOS_PM_URL:url,CODEX_THREAD_ID:'',DSH_SESSION_ID:'',RLM_SESSION_ID:'',COPILOT_AGENT_SESSION_ID:'',
  MEMOS_PM_BIND_SESSION:'',MEMOS_PM_BIND_CONTEXT:'',MEMOS_PM_CREATE_CONTEXT:'',MEMOS_PM_SESSION_ID:'',MEMOS_PM_CONVERSATION_ID:'',
  MCP_VM_CONVERSATION_ID:'',DOUBAO_OFFICE_ANSWER_MESSAGE_ID:''};
 if (!process.argv.includes('--skip-cli')) for (const [args,status] of [
  [['search','package check'],'CONTEXT_MISSING'],[['search','--query','package check'],'CONTEXT_MISSING'],
  [['add','package check'],'CONTEXT_MISSING'],[['space','list'],'CONTEXT_MISSING'],
  [['space','list','--bound'],'INVALID_INPUT'],
 ]) {
  await assert.rejects(exec(cli,args,{env:cliEnv}), error => {
   assert.equal(error.code,1);
   assert.equal(JSON.parse(error.stdout).status,status);
   return true;
  });
 }
 const {installAdapter,uninstallAdapter}=await import(pathToFileURL(join(pkg,'dist/adapters/installer.js')));
 const home=join(root,'home');await mkdir(home);await installAdapter('claude-code',{home,cwd:root});
 const settings=JSON.parse(await readFile(join(home,'.claude/settings.json'),'utf8'));
 assert.ok(JSON.stringify(settings).includes('dist/adapters/claude-code/index.js'));assert.ok(!JSON.stringify(settings).includes('/src/'));
 await uninstallAdapter('claude-code',{home,cwd:root});
 await installAdapter('codex-cli',{home,cwd:root});
 const codexConfig=await readFile(join(home,'.codex/config.toml'),'utf8');
 assert.match(codexConfig,/\[mcp_servers\.memos\]/);
 assert.match(codexConfig,/dist\/mcp\/server\.js/);
 const {handleMcp}=await import(pathToFileURL(join(pkg,'dist/mcp/server.js')));
 const tools=await handleMcp({jsonrpc:'2.0',id:1,method:'tools/list'});
 assert.equal(tools.result.tools.length,8);
 assert.equal(tools.result.tools[0].name,'search_project_memory');
 assert.ok(tools.result.tools.every(tool=>!Object.hasOwn(tool.inputSchema.properties,'args')));
 await uninstallAdapter('codex-cli',{home,cwd:root});
 assert.doesNotMatch(await readFile(join(home,'.codex/config.toml'),'utf8'),/\[mcp_servers\.memos\]/);
 const qwenwork=await installAdapter('qwenwork-cn',{home,cwd:root,skillDirectory:join(home,'.qwenworkcn/identities','a'.repeat(64),'skills')});
 assert.equal(qwenwork.files.filter(path=>path.endsWith('/SKILL.md')).length,4);
 const qwenSettings=JSON.parse(await readFile(join(home,'.qwenworkcn/settings.json'),'utf8'));
 assert.match(qwenSettings.hooks.UserPromptSubmit[0].hooks[0].command,/dist\/adapters\/qwenwork-cn\/index\.js/);
 await import(pathToFileURL(join(pkg,'dist/adapters/qwenwork-cn/index.js')));
 await uninstallAdapter('qwenwork-cn',{home,cwd:root,skillDirectory:join(home,'.qwenworkcn/identities','a'.repeat(64),'skills')});
 await installAdapter('opencode-v1',{home,cwd:root});
 const wrapper=await readFile(join(home,'.config/opencode/plugins/memos-project-memory.js'),'utf8');assert.match(wrapper,/dist\/adapters\/opencode-v1\/extension\/index.js/);
 await import(pathToFileURL(join(home,'.config/opencode/plugins/memos-project-memory.js')));
 await uninstallAdapter('opencode-v1',{home,cwd:root});
 const doubao=await installAdapter('doubao-work',{home,cwd:root});
 assert.deepEqual(doubao.files.toSorted(),skillFiles.map(path=>join(home,'DoubaoWork',path)).sort());
 const skillPath=doubao.files.find(path=>path.endsWith('/memos-memory/SKILL.md'));
 const skill=await readFile(skillPath,'utf8');
 assert.match(skill,/memos search/);
 assert.doesNotMatch(skill,/skill-runner|memos-pm/);
 if (!process.argv.includes('--skip-cli')) await assert.rejects(exec(cli,['search','package check'],{env:{...cliEnv,MCP_VM_CONVERSATION_ID:'1',DOUBAO_OFFICE_ANSWER_MESSAGE_ID:'2'}}),error=>{
  assert.equal(JSON.parse(error.stdout).status,'CONTEXT_MISSING');return true;
 });
 await uninstallAdapter('doubao-work',{home,cwd:root});
 for(const path of doubao.files)await assert.rejects(readFile(path),{code:'ENOENT'});
 console.log('PASS: clean npm install, compiled service, Viewer assets, CLI, hook/native installation and resource paths');
} finally {
 if(pid){try{process.kill(pid,'SIGTERM');}catch{} for(let i=0;i<50;i++){try{process.kill(pid,0);}catch{break;}await new Promise(r=>setTimeout(r,100));}}
 await rm(root,{recursive:true,force:true});
}
