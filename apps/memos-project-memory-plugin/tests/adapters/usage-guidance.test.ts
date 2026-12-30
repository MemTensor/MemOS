import test from 'node:test';
import assert from 'node:assert/strict';
import { processHook } from '../../src/adapters/_shared/hooks.ts';
import type { Send } from '../../src/adapters/opencode-v1/extension/bridge.ts';
import { createPlugin } from '../../src/adapters/cline-cli/extension/index.ts';
import piExtension from '../../src/adapters/pi/extension/index.ts';
import { skillBundle } from '../../src/adapters/_shared/skill-bundle.ts';

const recall = '个人记忆\n用户偏好：中文回答\n\n项目记忆\n保留中文与 source conversation_id="history"';
const send: Send = Object.assign(async () => ({
 sessionId:'hidden-session',conversationId:'hidden-turn',context:recall,overview:'',retrieval:{status:'FOUND' as const,content:recall},
}), {activation:async()=>true});

test('prompt carriers inject usage guidance without changing recalled text or publishing identities',async()=>{
 for(const [agent,name] of [['claude-code','UserPromptSubmit'],['cursor-cli','beforeSubmitPrompt'],['copilot-cli','userPromptTransformed'],['kimi-code','UserPromptSubmit'],['antigravity-cli','PreInvocation']]) {
  const output=await processHook(agent!,{hook_event_name:name,session_id:'native',sessionId:'native',cwd:'/tmp',prompt:'question',transformedPrompt:'question',turn_id:'turn',timestamp:1796875200000}, {request:send});
  const result=typeof output==='string'?output:JSON.stringify(output);
  assert.match(result,/MemOS usage guidance/,agent);
  assert.equal(result.split('MemOS usage guidance').length-1,1,agent);
  assert.match(result,/memos search/);
  assert.doesNotMatch(result,/memos add/);
  assert.doesNotMatch(result,/hidden-session|hidden-turn/);
  assert.ok(result.includes(typeof output==='string'?recall:JSON.stringify(recall).slice(1,-1)),agent);
 }
});

test('empty retrieval still supplies guidance; inactive integration supplies none',async()=>{
 const request:Send=Object.assign(async()=>({sessionId:'s',conversationId:'t',context:'',overview:'',retrieval:{status:'EMPTY' as const,content:''}}),{activation:async()=>true});
 const input={hook_event_name:'UserPromptSubmit',session_id:'native',cwd:'/tmp',prompt:'question',turn_id:'turn',timestamp:1796875200000};
 assert.match(JSON.stringify(await processHook('claude-code',input,{request})),/MemOS usage guidance/);
 request.activation=async()=>false;
 assert.equal(await processHook('claude-code',input,{request}),'');
});

test('WorkBuddy and the memory Skill lead with a recalled decision mismatch even for a pending proposal', async () => {
 const decision = '项目记忆\n\nDecisions (1)\n- [decisions id="retention"] [active] 导出文件保留 7 天。';
 const request: Send = Object.assign(async () => ({
  sessionId: 'session',
  conversationId: 'turn',
  context: decision,
  overview: '',
  retrieval: { status: 'FOUND' as const, content: decision },
 }), { activation: async () => true });
 const input = {
  hook_event_name: 'UserPromptSubmit',
  session_id: 'native',
  generation_id: 'turn',
  cwd: '/project',
  prompt: '我倾向把导出文件保留 30 天。先留到评审，发布口径暂时不变。',
 };
 const output: any = await processHook('workbuddy', input, { request });
 const context = output.hookSpecificOutput.additionalContext;
 const checkGuidance = (text: string) => {
  const guidance = text.replace(/\s+/g, ' ');
  assert.match(guidance, /Apply decisions still in effect/);
  assert.match(guidance, /Resume from the last verified result/);
  assert.match(guidance, /Reuse proven solutions when conditions match/);
  assert.match(guidance, /what was established earlier and how it affects this task/);
  assert.match(guidance, /lead the reply with an explicit reminder/);
  assert.match(guidance, /decision from project memory, .*specific difference/);
  assert.match(guidance, /even without a recorded conflict or when the user wants to keep the current rule/);
  assert.match(guidance, /Distinguish a proposal from a confirmed change/);
  assert.match(guidance, /Use the supplied results first/);
 };

 checkGuidance(context);
 assert.doesNotMatch(context, /memos add/);
 assert.ok(context.includes(decision));
 const files = await skillBundle('/skills');
 const skill = files.find(file => file.path === '/skills/memos-memory/SKILL.md');
 checkGuidance(skill?.text ?? '');
 for (const file of files.filter(file => file.path.startsWith('/skills/memos-memory/'))) {
  if (file === skill || file.path.endsWith('/writing.md')) assert.match(file.text, /only when the user explicitly asks to save/);
  assert.doesNotMatch(file.text, /proactively retain|proactive recording|proactively add|task work warrants retaining/i);
 }
});

test('Cline guidance alone neither suppresses later recall nor enters its user query or capture',async()=>{
 let content='',enabled=true;
 const events:any[]=[];
 const request:Send=Object.assign(async(event:any)=>{
  events.push(event);
  return {sessionId:'s',conversationId:event.turnKey??null,context:'',overview:'',retrieval:{status:content?'FOUND' as const:'EMPTY' as const,content}};
 },{activation:async()=>enabled});
 const plugin=createPlugin(request);
 plugin.setup({}, {session:{sessionId:'native'},cwd:'/tmp'});
 const user={id:'user',role:'user',content:'original query',timestamp:'2026-12-10T06:00:00.123Z'};
 const snapshot={agentId:'agent',runId:'first',messages:[user]};
 const first=await plugin.hooks.beforeRun({snapshot});
 assert.match(first.appendContext!,/MemOS usage guidance/);
 assert.doesNotMatch(first.appendContext!,/memos-project-memory-context/,'a guide-only message must not mark recall delivered');
 const guide={id:'guide',role:'user',content:first.appendContext,metadata:{displayRole:'system',userRunSpan:0}};
 content=recall;
 const next=await plugin.hooks.beforeRun({snapshot:{...snapshot,runId:'continued',messages:[user,guide]}});
 assert.ok(next.appendContext!.includes(recall));
 assert.doesNotMatch(next.appendContext!,/MemOS usage guidance/);
 assert.deepEqual(events.filter(event=>event.event==='turn-start').map(event=>event.userInput),['original query']);
 assert.ok(events.flatMap(event=>event.records??[]).every(record=>!JSON.stringify(record).includes('MemOS usage guidance')));
 const injected={...guide,id:'recall',content:next.appendContext};
 const third=await plugin.hooks.beforeRun({snapshot:{...snapshot,runId:'again',messages:[user,guide,injected]}});
 assert.deepEqual(third,{});
 enabled=false;
 assert.deepEqual(await plugin.hooks.beforeRun({snapshot:{...snapshot,runId:'inactive'}}),{});
});

test('Pi retains one guidance message in history while subsequent turns still receive verbatim recall',async()=>{
 const callbacks=new Map<string,(event:any,ctx:any)=>Promise<any>>();
 const entries:any[]=[];
 let content='',enabled=true;
 const events:any[]=[];
 const request:Send=Object.assign(async(event:any)=>{
  events.push(event);
  return {sessionId:'s',conversationId:event.turnKey??null,context:'',overview:'',retrieval:{status:content?'FOUND' as const:'EMPTY' as const,content}};
 },{activation:async()=>enabled});
 piExtension({on(name,callback){callbacks.set(name,callback);}},request);
 const ctx={cwd:'/tmp',sessionManager:{getSessionId:()=> 'native',getEntries:()=>entries}};
 await callbacks.get('input')!({source:'user',text:'first'},ctx);
 const first=await callbacks.get('before_agent_start')!({},ctx);
 assert.match(first.message.content,/MemOS usage guidance/);
 entries.push({id:'guide',type:'message',message:first.message});
 content=recall;
 await callbacks.get('input')!({source:'user',text:'second'},ctx);
 const second=await callbacks.get('before_agent_start')!({},ctx);
 assert.equal(second.message.content,recall);
 assert.deepEqual(events.filter(event=>event.event==='turn-start').map(event=>event.userInput),['first','second']);
 enabled=false;
 await callbacks.get('input')!({source:'user',text:'third'},ctx);
 assert.equal(await callbacks.get('before_agent_start')!({},ctx),undefined);
});

test('distributed Skills have English instructions and intact local reference links',async()=>{
 const bundle=await skillBundle('/skills');
 assert.equal(bundle.length,17);
 const paths=new Set(bundle.map(file=>file.path));
 for(const file of bundle){
  assert.doesNotMatch(file.text,/\p{Script=Han}/u,file.path);
  if(file.path.endsWith('/SKILL.md')){
   const frontmatter=/^---\nname: ([a-z0-9-]+)\ndescription: ([^\n]+)\n---\n/.exec(file.text);
   assert.ok(frontmatter,`${file.path}: valid flat Skill metadata`);
   assert.ok(file.path.endsWith(`/${frontmatter[1]}/SKILL.md`),'stable Skill identifier');
   assert.ok(frontmatter[2]!.length<=1024);
  }
  for(const link of file.text.matchAll(/\]\(([^)]+\.md)\)/g)){
   const target=new URL(link[1]!,`file://${file.path}`).pathname;
   assert.ok(paths.has(target),`${file.path}: broken reference ${link[1]}`);
  }
 }
});

test('automatic recall displays only safe failure notices and a single conflict reminder', async () => {
 const input={hook_event_name:'UserPromptSubmit',session_id:'native',cwd:'/tmp',prompt:'question',turn_id:'turn',timestamp:1796875200000};
 for (const [status,notice] of [['UNAVAILABLE','Memory retrieval is temporarily unavailable.'],
   ['CONTEXT_MISSING','Memory retrieval context is unavailable.'],['EMPTY','']] as const) {
  const request:Send=Object.assign(async()=>({sessionId:'s',conversationId:'t',context:'',overview:'',
   retrieval:{status,content:'',error:{message:'SECRET_ERROR'}}}),{activation:async()=>true});
  const output:any=await processHook('claude-code',input,{request});
  const text=output.hookSpecificOutput.additionalContext;
  assert.equal(text.match(/If relevant records show an unresolved dispute, explain the disputed\s+point and each position\./g)?.length, 1);
  assert.doesNotMatch(text,/SECRET_ERROR/);
  if(notice)assert.ok(text.endsWith(notice));
  else assert.doesNotMatch(text,/unavailable/);
  const {Bridge}=await import('../../src/adapters/opencode-v1/extension/bridge.ts');
  const bridge=new Bridge('opencode-v1','/tmp',request);
  await bridge.turn('native','turn',[],'question');
  assert.equal(bridge.context('native'),notice);
 }
});
