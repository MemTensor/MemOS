import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { randomUUID } from 'node:crypto';
import { request } from 'node:http';
import { mkdtempSync, rmSync, mkdirSync, openSync, closeSync, constants } from 'node:fs';
import { execFileSync } from 'node:child_process';
import fs, { open } from 'node:fs/promises';
import { syncBuiltinESMExports } from 'node:module';
import { contextWorkMs } from '../../src/adapters/_shared/deadline.ts';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { createLocalServer } from '../../src/server/http.ts';
import { maxBodyBytes, serviceRequest } from '../../src/adapters/_shared/client.ts';
import { Bridge } from '../../src/adapters/_shared/native-bridge.ts';
import type { AgentEvent } from '../../src/adapters/types.ts';
import { recoverCaptures } from '../../src/adapters/_shared/capture-inbox.ts';
import { PluginService } from '../helpers/configured-service.ts';

const frameSize = 2 * 1024 ** 2;
const first = Buffer.alloc(frameSize, 32);
const tail = Buffer.from('{}');
function headers(id: string, last = false, size = frameSize + tail.length) {
    return {'Content-Type':'application/octet-stream', 'x-memos-transfer':id, 'x-memos-api-version':'18',
        'Content-Range':'bytes '+(last ? frameSize+'-'+(size-1) : '0-'+(frameSize-1))+'/'+size};
}
// Use a dedicated connection so the virtual expiry clock cannot affect fetch's connection reuse.
// With no body, send one byte and require the server to decide before accepting the rest.
async function begin(url: string, metadata: ReturnType<typeof headers>, body?: Buffer) {
    const req = request(url, {method:'POST', agent:false, headers:{...metadata,'Content-Length':frameSize}});
    req.on('error', () => {});
    const reply = once(req, 'response', {signal:AbortSignal.timeout(1500)});
    try {
        if (body) req.end(body);
        else req.write(' ');
        const [response] = await reply;
        let text = '';
        for await (const chunk of response) text += chunk;
        return {status:response.statusCode, retry:response.headers['retry-after'], data:JSON.parse(text)};
    } finally { req.destroy(); }
}

async function fixture(t: TestContext) {
    const home = mkdtempSync(join(tmpdir(), 'capture-overload-'));
    const service = new PluginService(home, {home, codexRoots:[]});
    const commits: unknown[] = [];
    service.event = async event => {
        commits.push(event);
        return {captured:true, sessionId:'s', conversationId:'t', context:'', overview:''};
    };
    let lifecycle = 'ready';
    const server = createLocalServer(service, () => lifecycle);
    server.listen(0,'127.0.0.1');
    await once(server,'listening');
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    const url = 'http://127.0.0.1:'+address.port+'/api/events';
    t.after(async () => {
        server.closeAllConnections();
        await new Promise<void>(done => server.close(() => done()));
        await service.stop();
        rmSync(home,{recursive:true, force:true});
    });
    const frame = (id: string, last = false) => fetch(url,{method:'POST',headers:headers(id,last),body:last ? tail : first});
    return {url, frame, commits, server, home, service, drain:() => {lifecycle='draining';}};
}

test('draining accepts only registered frame tails and waits through event commit', async t => {
    const {url,frame,commits,server,drain}=await fixture(t);
    const id = randomUUID();
    const part = await frame(id);
    assert.equal(part.status,202);
    assert.equal((await part.json() as {offset:number}).offset,frameSize);
    drain();
    assert.equal((await frame(randomUUID())).status,503);
    assert.equal((await frame(randomUUID(),true)).status,503);
    const waiting = server.waitForTransfers(1500);
    const done = await frame(id,true);
    assert.equal(done.status,200);
    assert.equal((await done.json() as {captured:boolean}).captured,true);
    await waiting;
    assert.deepEqual(commits,[{}]);
    assert.equal((await fetch(url,{method:'POST',body:'{}',headers:{'Content-Type':'application/json'}})).status,503);
});

test('large request admission is before buffering, reserves a tail, and recovers after disconnect', async t => {
    const {url,frame,server,commits}=await fixture(t);
    const id = randomUUID();
    assert.equal((await frame(id)).status,202);
    const slow = () => {
        const req = request(url,{method:'POST',headers:{'Content-Type':'application/json','Content-Length':maxBodyBytes}});
        req.on('error',()=>{});
        return req;
    };
    const held = [slow(),slow()];
    for (const req of held) {
        const seen = once(server,'request');
        req.write(' ');
        await seen;
    }
    const excess=slow();
    try {
        const early = once(excess,'response',{signal:AbortSignal.timeout(1000)});
        excess.write(' ');
        const [busy]=await early;
        assert.equal(busy.statusCode,503);
        assert.equal(busy.headers['retry-after'],'1');
        busy.resume();
        assert.equal((await frame(id,true)).status,200);
        assert.equal(commits.length,1);
    } finally {
        for (const req of [...held,excess]) req.destroy();
    }
    await new Promise(resolve=>setTimeout(resolve,50));
    assert.equal((await frame(randomUUID())).status,202);
});

test('a FIFO in the capture inbox cannot block recovery before file type validation', {skip:process.platform==='win32'}, async t => {
    const home=mkdtempSync(join(tmpdir(),'capture-inbox-fifo-'));
    t.after(()=>rmSync(home,{recursive:true,force:true}));
    const dir=join(home,'capture-inbox');
    mkdirSync(dir);
    const path=join(dir,Date.now()+'-1-'+randomUUID()+'.json');
    execFileSync('mkfifo',[path]);
    let stuck=false;
    const release=setTimeout(()=>{
        stuck=true;
        closeSync(openSync(path,constants.O_RDWR | constants.O_NONBLOCK));
    },500);
    try { await recoverCaptures(home,home,async()=>assert.fail('not a capture'),()=>{}); }
    finally { clearTimeout(release); }
    assert.equal(stuck,false);
});

test('a timed-out disk write cannot acknowledge, reuse its ID or free a slot before actual cleanup', async t => {
    const {home,url,frame,commits,server}=await fixture(t);
    const sample=await open(join(home,'sample'),'wx');
    const prototype=Object.getPrototypeOf(sample);
    await sample.close();
    let release!: () => void;
    const stalled=new Promise<void>(resolve=>{release=resolve;});
    let started=false;
    t.mock.method(prototype,'writeFile',async () => {
        started=true;
        await stalled;
    }, {times:1});
    const id=randomUUID();
    try {
        const response=await fetch(url,{method:'POST',body:first,headers:{
            ...headers(id),'x-memos-deadline-at':String(Date.now()+400)
        }});
        assert.ok(started);
        assert.equal(response.status,408);
        assert.equal((await frame(id)).status,409);
        assert.equal((await frame(id,true)).status,409);
        assert.deepEqual(commits,[]);
    } finally {
        release();
    }
    await server.waitForTransfers(1000);
    assert.equal((await frame(id)).status,202);
    assert.equal((await frame(id,true)).status,200);
    assert.deepEqual(commits,[{}]);
});

test('fully read large bodies keep their admission until the handler finishes', async t => {
    const {url,service,commits}=await fixture(t);
    let release!: () => void;
    const stalled=new Promise<void>(resolve=>{release=resolve;});
    const event=service.event;
    service.event=async input=>{
        const result=await event(input);
        await stalled;
        return result;
    };
    const body=' '.repeat(maxBodyBytes-2)+'{}';
    const post=(signal?:AbortSignal)=>fetch(url,{method:'POST',body,headers:{'Content-Type':'application/json'},signal});
    const held=[post(),post(),post()];
    try {
        await t.waitFor(()=>assert.equal(commits.length,3));
        const busy=await post(AbortSignal.timeout(1000));
        assert.equal(busy.status,503);
        assert.equal(busy.headers.get('retry-after'),'1');
        assert.equal(commits.length,3);
    } finally {
        release();
        await Promise.all(held);
    }
    assert.equal((await post()).status,200);
});

test('expired v18 transfers retain their IDs and disk slots until actual close, then reject stale tails', {timeout:15000}, async t => {
    const {home, url, frame, server, commits} = await fixture(t);
    const id = randomUUID(), next = randomUUID();
    let release!: () => void, closing!: () => void;
    const blocked = new Promise<void>(resolve => { release = resolve; });
    const started = new Promise<void>(resolve => { closing = resolve; });
    const originalOpen = fs.open;
    const mock = t.mock.method(fs, 'open', async (...args: Parameters<typeof open>) => {
        const file = await originalOpen(...args);
        if (String(args[0]).startsWith(join(home, '.capture-'))) {
            const close = file.close;
            file.close = async () => { closing(); await blocked; return close.call(file); };
        }
        return file;
    });
    syncBuiltinESMExports();
    t.after(() => { release(); mock.mock.restore(); syncBuiltinESMExports(); });
    t.mock.timers.enable({apis:['setTimeout']});
    const initial = await begin(url, headers(id), first);
    assert.equal(initial.status, 202);
    assert.equal(initial.data.offset, frameSize);
    assert.equal((await begin(url, headers(id))).status, 409);
    for (let i = 1; i < 16; i++) assert.equal((await begin(url, headers(randomUUID()), first)).status, 202);
    assert.equal((await begin(url, headers(next))).status, 503);

    try {
        t.mock.timers.tick(contextWorkMs + 1);
        t.mock.timers.reset();
        await started;
        assert.equal((await begin(url, headers(id))).status, 409);
        assert.equal((await begin(url, headers(next))).status, 503);
    } finally { release(); }
    await server.waitForTransfers(3000);
    assert.equal((await frame(id, true)).status, 409);
    assert.equal((await frame(next)).status, 202);
    assert.equal((await frame(next, true)).status, 200);
    assert.deepEqual(commits, [{}]);
});

test('admission reserves the full segmented event through decoding and commit, including a tiny final frame', async t => {
    const {url, frame, service, commits, server} = await fixture(t);
    const capacity = 64 * 1024 ** 2;
    const id = randomUUID();
    assert.equal((await frame(id)).status, 202);
    const event = service.event;
    let release!: () => void;
    const blocked = new Promise<void>(resolve => { release = resolve; });
    service.event = async input => {
        const result = await event(input);
        await blocked;
        return result;
    };
    const commit = frame(id, true);
    try {
        await t.waitFor(() => assert.equal(commits.length, 1));
        let drained = false;
        const draining = server.waitForTransfers(3000).then(() => { drained = true; });
        const excess = await begin(url, headers(randomUUID(), false, capacity - frameSize));
        assert.equal(excess.status, 503);
        assert.equal(excess.retry, '1');
        assert.equal(drained, false, 'the transfer still owns its slot during final dispatch');
        release();
        await draining;
    } finally { release(); await commit; }
    assert.equal((await begin(url, headers(randomUUID(), false, capacity), first)).status, 202);
    assert.equal((await begin(url, headers(randomUUID(), false, frameSize + 1))).status, 503);
    assert.deepEqual(commits, [{}]);
});

test('oversized segmented events are rejected before buffering and do not leak reservations', async t => {
    const {url, frame, commits} = await fixture(t);
    const id = randomUUID();
    const excess = await begin(url, headers(id, false, 64 * 1024 ** 2 + 1));
    assert.equal(excess.status, 413);
    assert.equal(excess.data.code, 'CAPTURE_TOO_LARGE');
    assert.equal((await frame(id)).status, 202);
    assert.equal((await frame(id,true)).status, 200);
    assert.deepEqual(commits, [{}]);
});

async function nativeFixture(t: TestContext) {
    const {url, server, home, commits} = await fixture(t);
    const old = process.env.MEMOS_PM_URL;
    process.env.MEMOS_PM_URL = new URL(url).origin;
    t.after(() => {
        if (old === undefined) delete process.env.MEMOS_PM_URL;
        else process.env.MEMOS_PM_URL = old;
    });
    const statuses: number[] = [];
    server.on('request', (req, res) => {
        if (req.url === '/api/events' && req.headers['x-memos-api-version'] !== '18')
            res.once('finish', () => statuses.push(res.statusCode));
    });
    // A native sender with no staged receipt would normally defer an unconfirmed trace.
    const send = Object.assign((event: AgentEvent) => serviceRequest('/api/events', event),
        {createContext: async () => ({createContext:''})});
    return {url, commits:commits as AgentEvent[], statuses, bridge:new Bridge('pi', home, send)};
}

test('a native client treats 413 as final and sends the next trace without replaying the oversized record', async t => {
    const {bridge, statuses, commits} = await nativeFixture(t);
    await bridge.trace('session', {}, 'oversize', {role:'tool', content:'x'.repeat(64 * 1024 ** 2)}, 'turn');
    assert.deepEqual(statuses, [413]);
    await bridge.trace('session', {}, 'normal', {role:'assistant', content:'next'}, 'turn');
    assert.deepEqual(statuses, [413, 200]);
    assert.deepEqual(commits.flatMap(event => event.records?.map(record => record.sourceId)), ['normal']);
});

test('a merged capture rejected after 503 delivers both legal traces once and ends the turn once', async t => {
    const {url, bridge, statuses, commits} = await nativeFixture(t);
    const blocker = randomUUID(), total = 32 * 1024 ** 2;
    assert.equal((await begin(url, headers(blocker, false, total), first)).status, 202);
    const message = {role:'tool', content:'x'.repeat(33 * 1024 ** 2)};
    await bridge.trace('session', {}, 'a', message, 'turn-a');
    assert.deepEqual(statuses, [503]);

    // Finish the unrelated transfer before retrying. Each trace now fits by itself.
    for (let start = frameSize; start < total; start += frameSize) {
        const end = start + frameSize;
        const metadata = {...headers(blocker), 'Content-Range':`bytes ${start}-${end-1}/${total}`};
        const payload = end === total ? Buffer.concat([first.subarray(2), tail]) : first;
        assert.equal((await begin(url, metadata, payload)).status, end === total ? 200 : 202);
    }
    await bridge.dispatch('session','turn-end',[{sourceId:'b', raw:{}, message, nativeTurnId:'turn-b'}],'turn-b');
    assert.deepEqual(statuses.filter(status => status !== 202), [503, 413, 200, 200]);
    await bridge.trace('session', {}, 'c', {role:'user', content:'next'}, 'turn-c');
    assert.deepEqual(commits.slice(1).map(event => [event.event,event.turnKey,
        event.records?.map(record => [record.sourceId,record.nativeTurnId])]), [
        ['trace-available','turn-a',[['a','turn-a']]],
        ['turn-end','turn-b',[['b','turn-b']]],
        ['trace-available','turn-c',[['c','turn-c']]],
    ]);
});

test('a later staged receipt must not erase an earlier unstaged deferred trace on failure', async t => {
    const old = process.env.MEMOS_PM_URL;
    process.env.MEMOS_PM_URL = 'http://127.0.0.1:1';
    t.after(() => {
        if (old === undefined) delete process.env.MEMOS_PM_URL;
        else process.env.MEMOS_PM_URL = old;
    });
    const attempts: string[][] = [];
    const send = Object.assign(async (event: AgentEvent) => {
        attempts.push(event.records!.map(record => record.sourceId));
        if (attempts.length <= 2) throw new Error('unconfirmed');
        return {captured:true,sessionId:'s',conversationId:'t',context:'',overview:''};
    }, {
        stage: async (event: AgentEvent) => event.records![0]!.sourceId === 'staged' ? async () => {} : undefined,
        createContext: async () => ({createContext:''}),
    });
    const bridge = new Bridge('pi', '/fixture', send);
    await bridge.trace('s', {}, 'pending', undefined, 't');
    await bridge.trace('s', {}, 'staged', undefined, 't');
    await bridge.trace('s', {}, 'next', undefined, 't');
    assert.deepEqual(attempts, [['pending'], ['pending','staged'], ['pending','next']]);
});

test('a split defers only traces still unconfirmed and skips an individually oversized trace', async () => {
    const attempts: string[][] = [];
    const send = Object.assign(async (event: AgentEvent) => {
        const ids = event.records!.map(record => record.sourceId);
        attempts.push(ids);
        const key = ids.join(',');
        if (key === 'a' && attempts.length === 1 || key === 'a,b' || key === 'a,b,c' || key === 'c')
            throw new Error('unconfirmed');
        if (key === 'a,b,c,d' || key === 'b')
            throw Object.assign(new Error('over budget'), {code:'CAPTURE_TOO_LARGE'});
        return {captured:true,sessionId:'s',conversationId:'t',context:'',overview:''};
    }, {createContext:async () => ({createContext:''})});
    const bridge = new Bridge('pi','/fixture',send);
    for (const id of ['a','b','c','d','e']) await bridge.trace('s', {}, id, undefined, 't');
    assert.deepEqual(attempts, [
        ['a'], ['a','b'], ['a','b','c'], ['a','b','c','d'],
        ['a'], ['b'], ['c'], ['c','d','e'],
    ]);
});


test('a single trace callback over the wire budget delivers every legal record once', async t => {
    const {bridge, statuses, commits} = await nativeFixture(t);
    const message = {role:'tool', content:'x'.repeat(33 * 1024 ** 2)};
    const records = ['a','b'].map(sourceId => ({sourceId, raw:{}, message, nativeTurnId:'turn'}));
    const result = await bridge.dispatch('session','trace-available',records,'turn');
    assert.equal(result.captured, true);
    assert.deepEqual(statuses.filter(status => status !== 202), [413,200,200]);
    assert.deepEqual(commits.map(e => [e.event,e.turnKey,e.records?.map(r => r.sourceId)]), [
        ['trace-available','turn',['a']], ['trace-available','turn',['b']],
    ]);
});

test('a split turn starts once and a partial failure retries only the unconfirmed suffix', async () => {
    const accepted: string[][] = [];
    let busy = true;
    const send = Object.assign(async (event: AgentEvent) => {
        const ids = event.records!.map(record => record.sourceId);
        if (ids.length > 1) throw Object.assign(new Error('over budget'), {code:'CAPTURE_TOO_LARGE'});
        if (ids[0] === 'second' && busy) { busy = false; throw new Error('temporary'); }
        accepted.push([event.event, event.turnKey!, ...ids]);
        return {captured:true,sessionId:'s',conversationId:'t',context:'',overview:''};
    }, {createContext:async () => ({createContext:''})});
    const bridge = new Bridge('pi','/fixture',send);
    const records = ['first','second','third'].map(sourceId => ({sourceId,raw:{}}));
    await bridge.turn('s','t',records,'question');
    await bridge.trace('s', {}, 'next', undefined, 'other');
    assert.deepEqual(accepted, [
        ['turn-start','t','first'], ['trace-available','t','second'],
        ['trace-available','t','third'], ['trace-available','other','next'],
    ]);
});
