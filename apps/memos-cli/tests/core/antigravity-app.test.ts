import {test} from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp, rm, mkdir, writeFile, readFile} from 'node:fs/promises';
import { tmpdir } from 'node:os';
import {join} from 'node:path';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {createLocalServer} from '../../src/server/http.ts';
import {fileURLToPath, pathToFileURL} from 'node:url';
import {DatabaseSync} from 'node:sqlite';
import { PluginService, accountSpaces, configureAgent } from '../helpers/configured-service.ts';
import { desktopInput, desktopTurn } from '../../src/adapters/antigravity-app/conversation.ts';
import { processHook } from '../../src/adapters/_shared/hooks.ts';
import { appId } from '../../src/adapters/antigravity-app/projects.ts';
import { installAdapter, uninstallAdapter } from '../../src/adapters/installer.ts';

const ids=['11000000-0000-4000-8000-000000000001','22000000-0000-4000-8000-000000000002'];
const chats=['33000000-0000-4000-8000-000000000003','44000000-0000-4000-8000-000000000004'];
test('Antigravity App separates two sidebar projects on the same folder, including CLI, search and delivery',async t=>{
    const home=await mkdtemp(join(tmpdir(),'pm-antigravity-app-'));
    const config=join(home,'.gemini/config/projects'),data=join(home,'.gemini/antigravity');
    await mkdir(config,{recursive:true});await mkdir(data,{recursive:true});
    const db=new DatabaseSync(join(data,'conversation_summaries.db'));
    db.exec('CREATE TABLE conversation_summaries(conversation_id TEXT PRIMARY KEY, project_id TEXT)');
    const root=join(home,'workspace');
    await mkdir(root);
    for(const [index,id] of ids.entries()){
        await writeFile(join(config,id+'.json'),JSON.stringify({id,name:'Project '+index,isWorkspaceOnly:false,
            projectResources:{resources:[{folderUri:pathToFileURL(root).href}]}}));
        db.prepare('INSERT INTO conversation_summaries VALUES(?,?)').run(chats[index]!,id);
    }
    const service = new PluginService(join(home,'data'),{home,codexRoots:[]});
    t.after(async()=>{await service.close();db.close();await rm(home,{recursive:true,force:true});});
    configureAgent(home,appId);
    service.configure({apiKey:'fixture'});
    accountSpaces(service,'A','B','C');
    const sends:{query:string;spaces:string[]}[]=[];
    service.cloud.call=async (path,input:any)=>{
        if(path==='get/memory')return {topic_detail_list:[]} as any;
        if(path==='get/status')return {status:'completed'} as any;
        assert.ok(path==='search/memory'||path==='add/message',path);
        sends.push({query:input.query,spaces:input.space_ids});
        return (path==='search/memory'?{content:'match:'+input.space_ids[0]}:{success:true,task_id:'test-'+sends.length}) as any;
    };
    const projects=await service.projects(appId,true);
    assert.equal(projects.length,2);
    assert.deepEqual(projects.map(p=>p.root),[root,root]);
    await assert.rejects(service.bindProject({agentType:appId,root,spaceId:'A'}),/Antigravity/);
    const a=await service.bindProject({agentType:appId,hostProjectId:ids[0]!,spaceId:'A'});
    const b=await service.bindProject({agentType:appId,hostProjectId:ids[1]!,spaceId:'B'});
    assert.notEqual(a.scopeId,b.scopeId);
    assert.equal(service.store.projectForDirectory(root),undefined);
    const cli=service.store.bindProject('CLI',root,'C',service.config.value.baseUrl,'antigravity-cli');
    const read=()=>[a,b,cli].map(p=>service.store.binding(p.scopeId)?.spaceIds);
    assert.deepEqual(read(),[['A'],['B'],['C']]);
    assert.deepEqual((await service.projects(appId)).map(p=>p.spaceIds),[['A'],['B']]);
    const hook=(sessionId:string,name:string)=>processHook(appId,desktopInput({sessionId,workspaceRoot:root,turn_id:'one',
        hookEventName:name,prompt:'test '+sessionId,last_assistant_message:'answer'},name,home), {env:{HOME:home},request:event=>service.event(event)});
    for(const [i,id] of chats.entries()){
        const output=await hook(id,'PreInvocation');
        assert.match(JSON.stringify(output),new RegExp('match:'+['A','B'][i]));
        await hook(id,'Stop');
    }
    assert.deepEqual(sends.filter(s=>s.query).map(s=>s.spaces),[['A'],['B']]);
    const index=await service.sessionIndex();
    assert.deepEqual(index.sessions.filter(s=>s.agentType===appId).map(s=>s.projectId).sort(),[a.id,b.id].sort());
    assert.deepEqual(service.store.batches().map(b=>b.spaceIds).sort(),[['A'],['B']]);
    db.prepare('UPDATE conversation_summaries SET project_id=? WHERE conversation_id=?').run(ids[1]!,chats[0]!);
    const prior=service.store.session(String(index.sessions.find(s=>s.nativeSessionId===chats[0])!.id))!;
    assert.equal(service.store.memory.forSession(prior),undefined);
    assert.equal((await service.sessionIndex()).sessions.find(s=>s.nativeSessionId===chats[0])?.projectId,b.id);
    db.prepare('DELETE FROM conversation_summaries WHERE conversation_id=?').run(chats[0]!);
    assert.equal(service.store.memory.resolve(appId,root,true,chats[0]),undefined);
    service.unbind(a.scopeId,'A');
    assert.deepEqual(read(),[[],['B'],['C']]);
});

test('desktop and CLI hooks retain their own install records in the shared configuration',async t=>{
    const home=await mkdtemp(join(tmpdir(),'pm-agy-install-'));
    t.after(()=>rm(home,{recursive:true,force:true}));
    const homeConfig=join(home,'.gemini/config');
    await mkdir(homeConfig,{recursive:true});
    const path=join(homeConfig,'hooks.json'), other={existing:{Stop:[{command:'original'}]}};
    await writeFile(path,JSON.stringify(other));
    await writeFile(join(homeConfig,'mcp_config.json'),'');
    const desktop = await installAdapter(appId,{home});
    assert.equal((desktop.mcp as {status:string}).status,'configured');
    await uninstallAdapter(appId,{home});
    await installAdapter('antigravity-cli',{home});
    const before=JSON.parse(await readFile(path,'utf8'));
    await installAdapter(appId,{home});
    const actual=JSON.parse(await readFile(path,'utf8'));
    assert.equal(Object.keys(actual).length,3);
    await uninstallAdapter(appId,{home});
    assert.deepEqual(JSON.parse(await readFile(path,'utf8')),before);
});

test('desktop SQLite reads only the current visible messages and verifies the conversation identity',async t=>{
    const home=await mkdtemp(join(tmpdir(),'pm-agy-steps-'));
    const folder=join(home,'.gemini/antigravity/conversations');
    await mkdir(folder,{recursive:true});
    const session=chats[0]!;
    const db=new DatabaseSync(join(folder,session+'.db'));
    t.after(async()=>{db.close();await rm(home,{recursive:true,force:true});});
    db.exec('CREATE TABLE trajectory_meta(cascade_id TEXT); CREATE TABLE steps(idx INTEGER PRIMARY KEY,step_type INTEGER,status INTEGER,step_payload BLOB)');
    db.prepare('INSERT INTO trajectory_meta VALUES(?)').run(session);
    const add=db.prepare('INSERT INTO steps VALUES(?,?,3,?)');
    const text=(tag:number,value:string)=>Buffer.concat([Buffer.from([tag,Buffer.byteLength(value)]),Buffer.from(value)]);
    const step=(tag:number,...parts:Buffer[])=>{
        const body=Buffer.concat(parts);
        return Buffer.concat([Buffer.from([tag,1,body.length]),body]);
    };
    add.run(1,14,step(154,text(18,'first')));
    add.run(2,15,step(162,text(10,'old answer')));
    add.run(3,14,step(154,text(10,'environment'),text(18,'新问题')));
    assert.deepEqual(desktopTurn(session,home),{key:'antigravity:user:3',prompt:'新问题',answer:undefined});
    add.run(4,15,step(162,text(18,'private reasoning'),text(10,'reply')));
    assert.deepEqual(desktopTurn(session,home),{key:'antigravity:user:3',prompt:'新问题',answer:'reply'});
    db.prepare('UPDATE trajectory_meta SET cascade_id=?').run(chats[1]!);
    assert.equal(desktopTurn(session,home),undefined);
});

test('the desktop Hook executable resolves the sidebar membership before contacting the service',async t=>{
    const home = await mkdtemp(join(tmpdir(),'pm-agy-hook-'));
    const data=join(home,'.gemini/antigravity'), folder=join(home,'.gemini/config/projects');
    await mkdir(folder,{recursive:true});await mkdir(data,{recursive:true});
    const [id]=ids, [sessionId]=chats;
    const realProject = {id,name:'Desktop',isWorkspaceOnly:false,projectResources:{resources:[{folderUri:pathToFileURL(home).href}]}};
    await writeFile(join(folder,id+'.json'),JSON.stringify(realProject));
    const db=new DatabaseSync(join(data,'conversation_summaries.db'));
    db.exec('CREATE TABLE conversation_summaries(conversation_id TEXT PRIMARY KEY,project_id TEXT)');
    db.prepare('INSERT INTO conversation_summaries VALUES(?,?)').run(sessionId!,id!);
    const directory=join(home,'data'),service=new PluginService(directory,{home,codexRoots:[]});
    configureAgent(home,appId);service.configure({apiKey:'fixture'});accountSpaces(service,'test','auto-space');
    const created: string[] = [], queries: string[][] = [];
    service.cloud.call=async <T>(path:string,input:any)=>{
        if(path==='create/space') {
            created.push(input.space_name);
            return {space_id:'auto-space',space_name:input.space_name} as T;
        }
        if(path==='get/memory')return {topic_detail_list:[]} as T;
        assert.equal(path,'search/memory');
        queries.push(input.space_ids);
        return {content:'DESKTOP_MEMORY'} as T;
    };
    const server=createLocalServer(service);
    t.after(async()=>{server.closeAllConnections();server.close();await service.close();db.close();await rm(home,{recursive:true,force:true});});
    await service.bindProject({agentType:appId,hostProjectId:id!,spaceId:'test'});
    server.listen(0,'127.0.0.1');await once(server,'listening');
    const address=server.address();assert.ok(address&&typeof address!=='string');
    const promptTime = new Date().toISOString();
    const answerTime = new Date(Date.now()+100).toISOString();
    const run=async (conversationId:string,event:string)=>{
        const path=fileURLToPath(new URL('../../src/adapters/antigravity-app/index.ts',import.meta.url));
        const child=spawn(process.execPath,[path,event],{env:{HOME:home,PATH:process.env.PATH,MEMOS_PM_URL:'http://127.0.0.1:'+address.port,MEMOS_PM_DATA_DIR:directory},stdio:['pipe','pipe','pipe']});
        let stdout='',stderr='';
        child.stdout.on('data',part=>stdout+=part);child.stderr.on('data',part=>stderr+=part);
        child.stdin.end(JSON.stringify({conversationId,hookEventName:event,...(event==='PreInvocation'?{message:{chat_time:promptTime}}:{timestamp:answerTime}),turnId:'task',prompt:'Which project?',lastAssistantMessage:'answer'}));
        const [code]=await once(child,'close');assert.equal(code,0,stderr);
        return stdout;
    };
    assert.equal(await run(chats[1]!,'PreInvocation'),'');
    const out=JSON.parse(await run(sessionId!,'PreInvocation'));
    assert.match(out.injectSteps[0].ephemeralMessage,/DESKTOP_MEMORY/);
    await run(sessionId!,'Stop');
    assert.equal(service.store.batches().length,1);
    assert.deepEqual(service.store.batches()[0]?.spaceIds,['test']);
    const traced = service.store.rows('SELECT message FROM traces ORDER BY rowid').map(row=>JSON.parse(String(row.message)));
    assert.deepEqual(traced.map(message=>[message.role,message.chat_time]),[['user',promptTime],['assistant',answerTime]]);
    assert.deepEqual(created,[]);
    assert.deepEqual(queries,[['test']]);

    // The desktop may register the sidebar assignment after SessionStart.
    // The first verified user step must initialize its own project before recall.
    const second = chats[1]!, other = ids[1]!;
    await writeFile(join(folder,other+'.json'),JSON.stringify({...realProject,id:other,name:'Desktop promotion'}));
    db.prepare('INSERT INTO conversation_summaries VALUES(?,?)').run(second,other);
    const result=await run(second,'PreInvocation');
    assert.deepEqual(created,['Desktop promotion']);
    assert.match(result,/DESKTOP_MEMORY/);
    assert.deepEqual(queries,[['test'],['auto-space']]);
    await run(second,'PreInvocation');
    await run(second,'Stop');
    assert.deepEqual(created,['Desktop promotion']);
    assert.deepEqual((await service.projects(appId)).map(p=>p.spaceIds),[['test'],['auto-space']]);
    assert.deepEqual(service.store.batches().map(batch=>batch.spaceIds).sort(),[['auto-space'],['test']]);
    // Successful binding clears the retry guard. Check the durable binding instead.
    const scope = service.store.memory.resolve(appId,home,true,second);
    assert.ok(scope);
    assert.equal(service.store.row("SELECT count(*) AS n FROM bindings WHERE objectId=? AND spaceId='auto-space'",scope.id)?.n,1);
    assert.equal(service.store.row("SELECT count(*) AS n FROM sessions s JOIN turns u ON u.sessionId=s.id WHERE s.agentType=? AND s.nativeSessionId=?",appId,second)?.n,1);
});
