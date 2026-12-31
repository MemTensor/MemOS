import test from 'node:test';
import assert from 'node:assert/strict';
import { workbuddyModule, workbuddyToolOwner } from '../../src/adapters/workbuddy/native.ts';
import { mcpTools } from '../../src/mcp/tools.ts';

const rows=[
 {type:'message',id:'user',parentId:null,sessionId:'s',cwd:'/project',role:'user',timestamp:1797300000000,providerData:{conversationRequestId:'request-one'},content:'question'},
 {type:'function_call',id:'call-row',parentId:'user',sessionId:'s',cwd:'/project',name:'mcp__memos_project_memory__memos',callId:'call',providerData:{conversationRequestId:'request-one'}},
 {type:'message',id:'new-user',parentId:'call-row',sessionId:'s',cwd:'/project',role:'user',timestamp:1797300001000,providerData:{conversationRequestId:'request-two'},content:'next'},
];
test('WorkBuddy resolves a native call to its original user request rather than a newer user',()=>{
 assert.deepEqual(workbuddyToolOwner(rows,'s','call','/project'),{agentType:'workbuddy',nativeSessionId:'s',nativeTurnId:'request-one'});
});
test('WorkBuddy rejects foreign sessions, projects, missing parents and ambiguous call IDs',()=>{
 for(const input of [rows.filter(r=>r.id!=='user'),[...rows,{...rows[1],id:'other-call'}],rows.map(r=>r.id==='call-row'?{...r,providerData:{conversationRequestId:'request-two'}}:r)])
  assert.equal(workbuddyToolOwner(input,'s','call','/project'),undefined);
 assert.equal(workbuddyToolOwner(rows,'foreign','call','/project'),undefined);
 assert.equal(workbuddyToolOwner(rows,'s','call','/foreign'),undefined);
 assert.equal(workbuddyToolOwner(rows,'s','missing','/project'),undefined);
});

test('WorkBuddy registers the eight MCP schemas alongside the existing memos command',async()=>{
 const source=workbuddyModule('node','native.js');
 const {register}=await import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));
 const tools:any[]=[], handlers=new Map<string,Function>(), requests:any[]=[];
 register((event:string,filter:any,handler:Function)=>handlers.set(filter.tool??event,handler??filter));
 const host={tool:{register:(definition:unknown)=>tools.push(definition)},session:{id:()=> 's',cwd:()=>'/project'},
  process:{run:(_cmd:unknown,opts:{stdin:string})=>{requests.push(JSON.parse(opts.stdin));return {stdout:'{"ok":true}'};}}};
 await handlers.get('session.start')!(host,{},()=>{});
 assert.equal(tools[0].name,'memos');
 assert.deepEqual(tools.slice(1),mcpTools.map(tool=>({...tool,isDeferred:false})));
 const event={tool_use_id:'call',input:{args:['space','list']}};
 await handlers.get('memos')!(host,event);
 assert.deepEqual(requests.pop(),{sessionId:'s',callId:'call',cwd:'/project',args:event.input.args});
 for(const {name} of mcpTools){
  const input={query:'example'};
  await handlers.get(name)!(host,{...event,input});
  assert.deepEqual(requests.pop(),{sessionId:'s',callId:'call',cwd:'/project',tool:name,args:input});
  assert.equal((await handlers.get(name)!(host,{...event,agentId:'child'})).isError,true);
  assert.equal(requests.length,0);
 }
});
test('WorkBuddy MCP ownership requires the exact recorded tool and business arguments',()=>{
 const args={query:'question'},tool='search_project_memory';
 const transcript=[rows[0],{...rows[1],name:'mcp__memos_project_memory__'+tool,arguments:JSON.stringify(args)}];
 const owner=(name:string,input:unknown)=>workbuddyToolOwner(transcript,'s','call','/project',name,input);
 assert.equal(owner(tool,args)?.nativeTurnId,'request-one');
 assert.equal(owner('add_conclusions',args),undefined);
 assert.equal(owner(tool,{query:'changed'}),undefined);
 assert.equal(workbuddyToolOwner(transcript,'s','call','/project'),undefined);
 assert.equal(workbuddyToolOwner(rows,'s','call','/project',tool,args),undefined);
});

test('WorkBuddy native installation owns only its plugin entry and preserves other plugins on removal',async t=>{
 const {mkdtemp,mkdir,writeFile,readFile,rm}=await import('node:fs/promises'),{join}=await import('node:path');
 const {installAdapter,uninstallAdapter}=await import('../../src/adapters/installer.ts');
 const home=await mkdtemp('/tmp/memos-workbuddy-install-');t.after(()=>rm(home,{recursive:true,force:true}));
 await mkdir(join(home,'.workbuddy/plugins'),{recursive:true});
 await writeFile(join(home,'.workbuddy/plugins/installed_plugins.json'),JSON.stringify({version:2,plugins:{'other@local':[{installPath:'/other'}]}}));
 const previousPath = process.env.PATH;
 await writeFile(join(home,'workbuddy'),'#!/bin/sh\necho 5.13.1\n',{mode:0o755});
 process.env.PATH = home+':'+previousPath;
 t.after(()=>{process.env.PATH=previousPath;});
 await installAdapter('workbuddy',{home,cwd:home});
 const registry=JSON.parse(await readFile(join(home,'.workbuddy/plugins/installed_plugins.json'),'utf8'));
 assert.equal(registry.plugins['memos-project-memory@local'][0].scope,'user');
 assert.match(await readFile(join(home,'.workbuddy/plugins/memos-project-memory/hooks/index.js'),'utf8'),/isDeferred:false/);
 await uninstallAdapter('workbuddy',{home});
 assert.deepEqual(JSON.parse(await readFile(join(home,'.workbuddy/plugins/installed_plugins.json'),'utf8')).plugins,{'other@local':[{installPath:'/other'}]});
 assert.equal(JSON.parse(await readFile(join(home,'.workbuddy/settings.json'),'utf8')).enabledPlugins['memos-project-memory@local'],undefined);
});
