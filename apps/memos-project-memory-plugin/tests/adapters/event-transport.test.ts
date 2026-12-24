import test from 'node:test';
import assert from 'node:assert/strict';
import { run } from '../../src/cli/run.ts';
import { handleMcp } from '../../src/mcp/server.ts';
import { once } from 'node:events';
import { createHash } from 'node:crypto';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { codexProject, PluginService } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { captureTransfers } from '../../src/server/capture-transfer.ts';
import { contextWorkMs } from '../../src/adapters/_shared/deadline.ts';
import { Bridge } from '../../src/adapters/opencode-v1/extension/bridge.ts';
import { maxBodyBytes, serviceRequest } from '../../src/adapters/_shared/client.ts';
import { profiles } from '../../src/adapters/registry.ts';

test('each adapter transports large capture once, then a normal event, without touching source metadata', async t => {
    const home = mkdtempSync(join(tmpdir(),'memos-event-transfer-'));
    const service = new PluginService(home), server = createLocalServer(service);
    const old = process.env.MEMOS_PM_URL;
    t.after(() => {
        if (old === undefined) delete process.env.MEMOS_PM_URL; else process.env.MEMOS_PM_URL = old;
        server.close(); service.close(); rmSync(home,{recursive:true,force:true});
    });
    server.listen(0,'127.0.0.1'); await once(server,'listening');
    const address = server.address();
    if (!address || typeof address === 'string') throw new Error('missing local address');
    process.env.MEMOS_PM_URL = 'http://127.0.0.1:' + address.port;
    assert.equal(maxBodyBytes, 10 * 1024 * 1024);
    const content = '汉🙂'.repeat(Math.ceil(maxBodyBytes / 7));
    const received: unknown[] = [];
    service.event = async input => {
        received.push(input);
        return {sessionId:input.nativeSessionId,conversationId:'turn',context:'',overview:''};
    };
    for (const {agentId:agentType} of profiles) await t.test(agentType, async () => {
        const event = {agentType, nativeSessionId:'s', cwd:home, event:'trace-available',turnKey:'turn'};
        const large = {...event,records:[{sourceId:'r',raw:{content},message:{role:'tool',content,tool_call_id:'call',chat_time:'2026-12-10T12:00:00.000Z'}}]};
        await serviceRequest('/api/events',large);
        await serviceRequest('/api/events',event);
        assert.deepEqual(received.splice(0),[large,event]);
    });
    await assert.rejects(serviceRequest('/api/add',{content}),{code:'PAYLOAD_TOO_LARGE'});
    const cli = await run(['add',content],undefined,{});
    assert.equal(cli.error?.code,'PAYLOAD_TOO_LARGE');
    const mcp=await handleMcp({jsonrpc:'2.0',id:1,method:'tools/call',params:{name:'search_project_memory',arguments:{query:content}}},
        {context:async()=> 'fixture',run:async()=>serviceRequest('/api/mcp',{content})});
    assert.equal(mcp?.result.structuredContent.error.code,'PAYLOAD_TOO_LARGE');
    const frame = (range:string,chunk:string,id:string,digest:string) => fetch(process.env.MEMOS_PM_URL+'/api/events',{
        method:'POST',body:chunk,headers:{'Content-Type':'application/octet-stream','Content-Range':range,
            'x-memos-transfer':id, 'x-memos-sha256':digest},
    });
    const data = JSON.stringify({value:'z'.repeat(maxBodyBytes)});
    const digest = createHash('sha256').update(data).digest('hex');
    const id = crypto.randomUUID(), first = 'bytes 0-'+(maxBodyBytes-1)+'/'+data.length;
    const last = 'bytes '+maxBodyBytes+'-'+(data.length-1)+'/'+data.length;
    const end = data.slice(maxBodyBytes);
    assert.equal((await frame(last,end,id,digest)).status,409);
    assert.equal((await frame(first,data.slice(0,maxBodyBytes),id,digest)).status,202);
    assert.equal((await frame(first,data.slice(0,maxBodyBytes),id,digest)).status,409);
    assert.equal((await frame(last,end,id,'0'.repeat(64))).status,409);
    assert.equal((await frame(last,end.replace('z','x'),id,digest)).status,400);
    assert.equal((await frame(last,end,id,digest)).status,409);
    assert.deepEqual(received,[]);
    // Cross the former whole-event ceiling and a UTF-8 character boundary.
    const raw = {role:'toolResult',content:'🙂汉'.repeat(Math.ceil(33 * 1024 * 1024 / 7)),toolCallId:'big'};
    const event = {agentType:'pi',nativeSessionId:'big',cwd:home,event:'trace-available',turnKey:'turn',
        records:[{sourceId:'first',raw:{message:raw},message:{...raw,role:'tool',chat_time:'2026-12-10T12:00:00.000Z'}},
            {sourceId:'after',raw:{message:{content:'raw'}},message:{role:'assistant',content:'different'}}]};
    const sizes: number[] = [];
    server.on('request', req => { if(req.url==='/api/events') sizes.push(Number(req.headers['content-length'])); });
    await serviceRequest('/api/events',event);
    assert.deepEqual(sizes.slice(0,-1),[maxBodyBytes,maxBodyBytes,maxBodyBytes]);
    assert.ok(sizes.at(-1)! > 0 && sizes.at(-1)! < maxBodyBytes);
    assert.deepEqual(received.splice(0),[event]);

});

test('interrupted v18 transfers expire, release disk slots and never commit stale tails', async t => {
    const dir = mkdtempSync(join(tmpdir(), 'memos-spool-'));
    t.mock.timers.enable({apis:['setTimeout']});
    const spool = captureTransfers(dir, 1, () => {});
    t.after(() => { spool.close(); rmSync(dir, {recursive:true,force:true}); });
    const bytes = Buffer.alloc(2 * 1024 ** 2, 32), size = bytes.length;
    const id = crypto.randomUUID(), next = crypto.randomUUID();
    const frame = (key: string, tail = false) => spool.receive({
        'x-memos-api-version':'18', 'x-memos-transfer':key,
        'content-range': 'bytes ' + (tail ? size+'-'+size : '0-'+(size-1)) + '/' + (size+1)
    }, tail ? Buffer.from('1') : bytes);
    const first = frame(id);
    await assert.rejects(frame(id), {status:409});
    assert.equal(await first,size);
    await assert.rejects(frame(next), {status:503});
    t.mock.timers.tick(contextWorkMs+1);
    await assert.rejects(frame(id,true), {status:409});
    assert.equal(await frame(next),size);
    assert.equal(await frame(next,true), ' '.repeat(size)+'1');
});

test('Pi serializes a segmented tool result before the following trace and stores each once', async t => {
    const home = mkdtempSync(join(tmpdir(),'memos-order-'));
    const service = new PluginService(home), server = createLocalServer(service);
    const old = process.env.MEMOS_PM_URL;
    t.after(async () => {
        if (old === undefined) delete process.env.MEMOS_PM_URL; else process.env.MEMOS_PM_URL = old;
        await new Promise<void>(done => server.close(() => done()));
        service.close(); rmSync(home,{recursive:true,force:true});
    });
    server.listen(0,'127.0.0.1'); await once(server,'listening');
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    process.env.MEMOS_PM_URL = 'http://127.0.0.1:' + address.port;
    service.configure({apiKey:'fixture', paused:true});
    service.store.bindProject('fixture',home,'space',service.config.value.baseUrl,'pi');
    const session = service.store.registerSession({agentType:'pi',nativeSessionId:'s',cwd:home});
    service.store.startTurn(session.id,'turn');
    const bridge = new Bridge('pi',home, input => serviceRequest('/api/events', input));
    const now = Date.now()+1000;
    const tool = {role:'tool',content:'z'.repeat(maxBodyBytes+1),chat_time:new Date(now).toISOString(),tool_call_id:'call'};
    const after = {role:'assistant',content:'after',chat_time:new Date(now+1).toISOString()};
    await Promise.all([bridge.trace('s',{message:tool},'first',tool,'turn'),bridge.trace('s',{message:after},'second',after,'turn')]);
    const rows=service.store.rows('SELECT message FROM traces WHERE sessionId=? ORDER BY id',session.id).map(row=>JSON.parse(String(row.message)));
    assert.deepEqual(rows.map(m=>[m.role,m.chat_time,m.tool_call_id]),[['tool',tool.chat_time,'call'],['assistant',after.chat_time,undefined]]);
    assert.equal(rows[0].content.length,tool.content.length);
    assert.ok(rows[0].content===tool.content);
    assert.equal(rows[1].content,'after');
});

test('each registered agent rejects swapped channels, foreign owners and the previous turn', async t => {
    const home = mkdtempSync(join(tmpdir(),'memos-channel-matrix-'));
    const service = new PluginService(home, { home, codexRoots: [] });
    t.after(() => {service.close();rmSync(home,{recursive:true,force:true});});
    service.configure({apiKey:'fixture'});
    // Native source evidence is exercised by the separate Codex and Doubao fixtures.
    t.mock.method(service.codex, 'toolTurn', async () => true);
    t.mock.method(service.doubao, 'verifies', async () => true);
    for (const {agentId:agentType} of profiles) await t.test(agentType, async () => {
        const cwd = join(home,agentType), nativeSessionId = 'same-session';
        const nativeProject = agentType === 'codex-cli' ? codexProject(service.store, cwd, [nativeSessionId], 'fixture') : undefined;
        service.store.bindProject('fixture',cwd,'space',service.config.value.baseUrl,agentType, '', false, nativeProject);
        const identity = {agentType,nativeSessionId,nativeTurnId:'one',cwd,event:'turn-start'};
        const cli = service.store.creation.observe(identity).createContext;
        const owner = {agentType,nativeSessionId,nativeTurnId:'one'};
        const mcp = (await service.bindMcpContext({...owner,context:cli})).context;
        assert.equal(mcp,'');
        const native = agentType === 'doubao-work' ? {agentType,nativeSessionId,answerId:'1'} : owner;
        if (agentType === 'doubao-work') t.mock.method(service.doubao,'bindContext',async()=>cli);
        if (agentType === 'codex-cli') t.mock.method(service,'codexToolContext' as any,async()=>({context:cli}));
        const token = (await service.bindMcpContext(native)).context;
        if (agentType === 'doubao-work') {
            assert.equal(token,'');
            assert.equal((await service.bindContext(native)).context,cli);
        } else {
            assert.ok(token && token!==cli);
            assert.equal((await service.bindContext({...owner,context:token})).context,'');
            assert.equal((await service.bindMcpContext({...owner,context:token})).context,token);
        }
        assert.equal((await service.bindContext({...owner,context:cli})).context,cli);
        for(const conflict of [{nativeSessionId:'wrong'},{nativeTurnId:'wrong'},{agentType:'wrong'}]){
            assert.equal((await service.bindContext({...owner,...conflict,context:cli})).context,'');
            assert.equal((await service.bindMcpContext({...owner,...conflict,context:token})).context,'');
        }
        const next = service.store.creation.observe({...identity,nativeTurnId:'two'}).createContext;
        assert.ok(next && next!==cli);
        assert.equal((await service.bindContext({context:cli})).code,'CONTEXT_EXPIRED');
        if (agentType !== 'doubao-work') assert.equal((await service.bindMcpContext({context:token})).code,'CONTEXT_EXPIRED');
        service.store.creation.observe({...identity,event:'turn-end',nativeTurnId:'two'});
        assert.equal(await service.projectContext(next),undefined);
    });
});

test('per-agent durable capture keeps source time and linkage when a call is skipped and a large result is split', async t => {
    const home = mkdtempSync(join(tmpdir(),'memos-upload-matrix-'));
    const service = new PluginService(home, {home, codexRoots:[]});
    t.after(()=>{service.close();rmSync(home,{recursive:true,force:true});});
    service.configure({apiKey:'fixture', uploadMaxTokens:200});
    const {store,deliveries}=service;
    for(const {agentId:agentType} of profiles) await t.test(agentType,()=>{
        const cwd=join(home,agentType), nativeSessionId='session';
        const nativeProject = agentType === 'codex-cli' ? codexProject(store, cwd, [nativeSessionId], 'fixture') : undefined;
        store.bindProject('fixture',cwd,'space',service.config.value.baseUrl,agentType, '', false, nativeProject);
        const session=store.registerSession({agentType,nativeSessionId,cwd});
        store.startTurn(session.id,'turn');
        const large='tool output '.repeat(160);
        const now=Date.now()+1000;
        const records=[
            {role:'user',source:{kind:'user'},content:'question'},
            {role:'assistant',content:'',tool_calls:[{id:'huge',function:{name:'run',arguments:large}},{id:'ok',function:{name:'run',arguments:'{}'}}]},
            {role:'tool',tool_call_id:'huge',content:'skip this result'},
            {role:'tool',tool_call_id:'ok',content:large},
            {role:'assistant',content:'next'},
        ].map((body,i)=>{
            const chat_time=new Date(now+i).toISOString(),message={...body,id:'source-'+i,chat_time};
            return {sourceId:message.id,nativeTurnId:'turn',raw:{timestamp:chat_time,message},message};
        });
        assert.equal(store.capture(session.id,records),records.length);
        store.finalizeTurn(session.id,'turn');
        deliveries.queueLive();
        const traces=store.rows('SELECT message FROM traces WHERE sessionId=? ORDER BY id',session.id).map(row=>JSON.parse(String(row.message)));
        assert.deepEqual(traces.map(m=>m.chat_time),records.map(record=>record.message.chat_time));
        assert.equal(traces[1].tool_calls[0].function.arguments,large);
        const messages=store.rows("SELECT b.messages FROM batches b JOIN batch_deliveries d ON d.batchId=b.id WHERE b.sessionId=? AND d.status='pending' ORDER BY b.rowid",session.id)
            .flatMap(row=>JSON.parse(String(row.messages)));
        const results=messages.filter(m=>m.role==='tool');
        assert.ok(results.length>1);
        assert.equal(results.map(m=>m.content).join(''),large);
        assert.ok(results.every(m=>m.tool_call_id==='ok'&&m.chat_time===records[3]!.message.chat_time));
        assert.deepEqual(messages.flatMap(m=>m.tool_calls??[]).map(call=>call.id),['ok']);
        assert.equal(messages.at(-1).content,'next');
        for (const d of store.rows('SELECT d.* FROM batch_deliveries d JOIN batches b ON b.id=d.batchId WHERE b.sessionId=?',session.id))
            deliveries.update(d,{status:'accepted',attempts:1,taskId:'receipt-'+d.batchId});
        const chat_time=new Date(now+5).toISOString(),message={role:'assistant',content:'late',id:'late',chat_time};
        const late={sourceId:'late',nativeTurnId:'turn',raw:{timestamp:chat_time,message},message};
        assert.equal(store.capture(session.id,[late]),1);
        deliveries.queueLive();
        assert.equal(store.capture(session.id,[late]),0);
        deliveries.queueLive();
        const delta=store.rows("SELECT b.messages FROM batches b JOIN batch_deliveries d ON d.batchId=b.id WHERE b.sessionId=? AND d.status='pending'",session.id)
            .flatMap(row=>JSON.parse(String(row.messages)));
        assert.deepEqual(delta.map(m=>[m.content,m.chat_time]),[['late',chat_time]]);
    });
});
