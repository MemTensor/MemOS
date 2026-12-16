import test from 'node:test';
import assert from 'node:assert/strict';
import { workbuddyToolOwner } from '../../src/adapters/workbuddy/native.ts';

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

test('WorkBuddy native installation owns only its plugin entry and preserves other plugins on removal',async t=>{
 const {mkdtemp,mkdir,writeFile,readFile,rm}=await import('node:fs/promises'),{join}=await import('node:path');
 const {installAdapter,uninstallAdapter}=await import('../../src/adapters/installer.ts');
 const home=await mkdtemp('/tmp/memos-workbuddy-install-');t.after(()=>rm(home,{recursive:true,force:true}));
 await mkdir(join(home,'.workbuddy/plugins'),{recursive:true});
 await writeFile(join(home,'.workbuddy/plugins/installed_plugins.json'),JSON.stringify({version:2,plugins:{'other@local':[{installPath:'/other'}]}}));
 await installAdapter('workbuddy',{home,cwd:home});
 const registry=JSON.parse(await readFile(join(home,'.workbuddy/plugins/installed_plugins.json'),'utf8'));
 assert.equal(registry.plugins['memos-project-memory@local'][0].scope,'user');
 assert.match(await readFile(join(home,'.workbuddy/plugins/memos-project-memory/hooks/index.js'),'utf8'),/isDeferred:false/);
 await uninstallAdapter('workbuddy',{home});
 assert.deepEqual(JSON.parse(await readFile(join(home,'.workbuddy/plugins/installed_plugins.json'),'utf8')).plugins,{'other@local':[{installPath:'/other'}]});
 assert.equal(JSON.parse(await readFile(join(home,'.workbuddy/settings.json'),'utf8')).enabledPlugins['memos-project-memory@local'],undefined);
});
