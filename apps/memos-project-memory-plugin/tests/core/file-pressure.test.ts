import assert from 'node:assert/strict';
import { once } from 'node:events';
import { execFile, execFileSync } from 'node:child_process';
import { promisify } from 'node:util';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import test from 'node:test';
import { PluginService } from '../../src/server/service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { FileIO } from '../../src/server/file-io.ts';
import { codexAuthorization } from '../../src/adapters/codex-cli/authorization.ts';

test('background scans wait for admission to release completed reads', async () => {
    const io = new FileIO();
    const reads = ['capture.codex-cli', 'titles'].map(op => io.run(op, async () => {}));
    await Promise.resolve();
    assert.equal(io.canScan, false);
    await Promise.all(reads);
    assert.equal(io.canScan, true);
    io.close();
});

test('a slow authorization lookup is shared until its real I/O settles, including after timeout', {timeout: 12000}, async t => {
    const home = mkdtempSync(join(tmpdir(), 'memos-authorization-'));
    const service = new PluginService(home, {home}), server = createLocalServer(service);
    let finish!: (result:{status:'active'})=>void;
    const pending = new Promise<{status:'active'}>(resolve=>{finish=resolve;});
    const lookup = t.mock.method(codexAuthorization, 'check', () => pending);
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    const url = 'http://127.0.0.1:' + address.port;
    t.after(async () => {
        finish({status:'active'});
        server.closeAllConnections();
        await new Promise<void>(resolve => server.close(() => resolve()));
        await service.stop();
        rmSync(home, {recursive:true,force:true});
    });
    const check = async () => {
        const response = await fetch(url+'/api/adapters/codex-cli/authorization', {signal:AbortSignal.timeout(6500)});
        return response.json() as Promise<{status:string}>;
    };
    const first = Promise.all(Array.from({length:8},check));
    const results = await first.catch(error => { throw new Error('authorization deadline exceeded: '+error); });
    assert.deepEqual(results.map(value => value.status), Array(8).fill('unknown'));
    assert.equal(lookup.mock.callCount(),1);
    assert.equal((await check()).status,'unknown');
    assert.equal(lookup.mock.callCount(),1,'caller cancellation must not release the underlying read');
    finish({status:'active'});
    await delay(5);
    assert.equal((await check()).status,'active');
    assert.equal(lookup.mock.callCount(),2,'no stale result after completion');
});

test('a saturated file pool leaves cached Viewer and health available, reports loss of progress and recovers', {
    skip:process.platform==='win32',timeout:30000
}, async t => {
    const home = mkdtempSync(join(tmpdir(),'memos-io-'));
    t.after(()=>rmSync(home,{recursive:true,force:true}));
    // A separate process fixes the libuv pool size before any module loads. Occupy only its own threads.
    const pipe = join(home,'pending');
    execFileSync('mkfifo',[pipe]);
    const entry = join(home,'run.mjs');
    writeFileSync(entry, `
        import assert from 'node:assert/strict';
        import { once } from 'node:events';
        import { open } from 'node:fs/promises';
        import { openSync, closeSync, constants } from 'node:fs';
        import { setTimeout as delay } from 'node:timers/promises';
        import { PluginService } from ${JSON.stringify(new URL('../../src/server/service.ts',import.meta.url).href)};
        import { createLocalServer } from ${JSON.stringify(new URL('../../src/server/http.ts',import.meta.url).href)};
        const home=process.env.HOME, service=new PluginService(home,{home}), server=createLocalServer(service);
        server.listen(0,'127.0.0.1');
        await once(server,'listening');
        const url='http://127.0.0.1:'+server.address().port;
        const get=path=>fetch(url+path,{signal:AbortSignal.timeout(1500)});
        const health=async()=> (await get('/api/health')).json();
        const wait=async (fn,ms)=>{
            const end=performance.now()+ms;
            while(!await fn()) {assert.ok(performance.now()<end,'expected health transition');await delay(100);}
        };
        service.start();
        process.on('unhandledRejection',err=>{console.error(err);process.exit(1);});
        const requests=[];
        let problem;
        try {
            const baseline=await (await get('/')).text();
            assert.match(baseline,/<html/);
            const script=await (await get('/app.js')).text();
            const pid=(await health()).pid;
            for(let i=0;i<4;i++) requests.push(open('pending','r').then(handle=>handle.close()));
            await delay(150);
            assert.equal((await health()).state,'ready');
            assert.equal(await (await get('/')).text(),baseline);
            assert.equal(await (await get('/app.js')).text(),script);
            await wait(async()=>['degraded','stalled'].includes((await health()).capabilities.fileIO),10000);
            const status=await (await get('/api/runtime/diagnostics')).json();
            assert.ok(status.oldestPendingMs>=2000);
            assert.equal(status.probesInFlight,1);
            assert.ok(!JSON.stringify(status).includes(home));
            assert.equal((await health()).pid,pid);
        } catch (error) {problem=error;} finally {
            const fd=openSync('pending',constants.O_RDWR | constants.O_NONBLOCK);
            await Promise.all(requests);
            closeSync(fd);
        }
        if(problem) {console.error(problem);process.exit(1);}
        await wait(async()=>(await health()).capabilities.fileIO==='ok',10000);
        assert.equal((await (await get('/api/runtime/diagnostics')).json()).probesInFlight,0);
        await new Promise(resolve=>server.close(resolve));
        await service.stop();
    `);
    await promisify(execFile)(process.execPath,[entry],{cwd:home,env:{HOME:home,PATH:process.env.PATH,UV_THREADPOOL_SIZE:'4',MEMOS_PM_DATA_DIR:home},timeout:26000,killSignal:'SIGKILL'});
});

test('a non-regular installation record cannot pin a polling pass or an authorization check', {
    skip: process.platform==='win32', timeout:12000
}, async t => {
    const home = mkdtempSync(join(tmpdir(), 'memos-manifest-'));
    t.after(()=>rmSync(home,{recursive:true,force:true}));
    const dir=join(home,'.memos-project-memory','adapters');
    mkdirSync(dir,{recursive:true});
    execFileSync('mkfifo',[join(dir,'codex-cli.json')]);
    const code=`
        import assert from 'node:assert/strict';
        import { adapterConfigured } from ${JSON.stringify(new URL('../../src/adapters/_shared/installation.ts',import.meta.url).href)};
        import { codexAuthorization } from ${JSON.stringify(new URL('../../src/adapters/codex-cli/authorization.ts',import.meta.url).href)};
        assert.equal(adapterConfigured('codex-cli'),false);
        assert.equal((await codexAuthorization.check()).status,'unknown');
    `;
    await promisify(execFile)(process.execPath,['--input-type=module','-e',code],{
        cwd:home,env:{HOME:home,PATH:process.env.PATH},timeout:6000,killSignal:'SIGKILL',
    });
});

test('a burst of file reads cannot displace live work or start after its queue deadline', {timeout: 5000}, async t => {
    const home = mkdtempSync(join(tmpdir(), 'memos-read-budget-'));
    const service = new PluginService(home, {home});
    let release!: () => void;
    const pending = new Promise<void>(resolve => { release = resolve; });
    t.after(async () => { release(); await service.stop(); rmSync(home,{recursive:true,force:true}); });
    const running = ['catalog', 'authorization'].map(name => service.io.run(name, () => pending));
    let started = 0;
    const callers = Array.from({length:100}, () => service.io.run('projects', async () => { started++; }));
    const results = Promise.allSettled(callers);
    const pressure = service.runtimeDiagnostics();
    assert.equal(pressure.active.length, 2);
    assert.equal(pressure.queued, 8);
    assert.equal(pressure.fileIO, 'busy');
    // AbortSignal.timeout is unref'ed. Keep this test alive while the actual queue deadlines expire.
    await delay(350);
    for (const result of await results) {
        assert.ok(result.status === 'rejected' && result.reason.code === 'IO_BUSY');
    }
    assert.equal(service.runtimeDiagnostics().queued, 0);
    assert.equal(service.runtimeDiagnostics().active.length, 2);
    assert.equal(service.runtimeDiagnostics().rejected, 100);
    release();
    await Promise.all(running);
    assert.equal(started, 0, 'expired callers must never execute, even after real capacity returns');
    assert.equal(await service.io.run('projects', async () => ++started), 1);
    assert.equal(service.runtimeDiagnostics().active.length, 0);
});

test('healthy probes cannot mask two blocked file slots after every waiter times out', {timeout:18000}, async t => {
    const home = mkdtempSync(join(tmpdir(), 'memos-no-progress-'));
    const service = new PluginService(home, {home});
    let release!: () => void;
    const stuck = new Promise<void>(resolve => { release = resolve; });
    service.io.start(home);
    const tick = setInterval(() => service.io.tick(home), 250);
    const running = ['authorization', 'projects'].map(name => service.io.run(name, () => stuck));
    t.after(async () => {
        clearInterval(tick);
        release();
        await Promise.allSettled(running);
        await service.stop();
        rmSync(home,{recursive:true,force:true});
    });
    await Promise.all(Array.from({length:10}, () => assert.rejects(
        service.io.run('catalog', async () => assert.fail('no free slot')), {code:'IO_BUSY'})));
    assert.equal(service.runtimeDiagnostics().queued, 0);
    assert.equal(service.runtimeDiagnostics().rejected, 10);
    await t.waitFor(() => assert.equal(service.runtimeHealth().fileIO, 'degraded'), {timeout:4000});
    assert.equal(service.runtimeHealth().reason, 'IO_NO_PROGRESS');
    await t.waitFor(() => assert.equal(service.runtimeHealth().fileIO, 'stalled'), {timeout:10500});
    assert.ok(service.runtimeDiagnostics().recent.filter(task => task.operation === 'probe' && task.ok).length >= 2);
    await assert.rejects(service.io.run('catalog', async () => assert.fail('admitted during stall')), {code:'IO_STALLED'});
    release();
    await Promise.all(running);
    assert.equal(await service.io.run('projects', async () => 'available'), 'available');
    assert.equal(service.runtimeHealth().fileIO, 'ok');
});

test('one stuck Agent cannot stop peer polling or masquerade as healthy capture', {timeout:13000}, async t => {
    const home = mkdtempSync(join(tmpdir(), 'memos-host-progress-'));
    const service = new PluginService(home, {home});
    let release!: () => void;
    const stuck = new Promise<void>(resolve => { release = resolve; });
    const slow = t.mock.method(service.claude, 'flush', () => stuck);
    const cursor = t.mock.method(service.cursor, 'flush', async () => {});
    const codex = t.mock.method(service.codex, 'flush', async () => false);
    t.after(async () => { release(); await service.stop(); rmSync(home,{recursive:true,force:true}); });
    service.start();
    await t.waitFor(() => assert.equal(slow.mock.callCount(), 1), {timeout:4000});
    await t.waitFor(() => {
        assert.ok(cursor.mock.callCount() >= 2, 'Cursor must continue across multiple ticks');
        assert.ok(codex.mock.callCount() >= 2, 'Codex must continue across multiple ticks');
        assert.equal(service.runtimeHealth().capture, 'degraded');
    }, {timeout:5000});
    assert.equal(slow.mock.callCount(), 1, 'do not attach another reader to the hung source');
    assert.ok(service.runtimeDiagnostics().active.some(task => task.operation.includes('claude') && task.ageMs >= 2000));
    assert.equal(await service.io.run('projects', async () => 42), 42);
    release();
    await t.waitFor(() => {
        assert.ok(slow.mock.callCount() >= 2);
        assert.equal(service.runtimeHealth().capture, 'ok');
    }, {timeout:3000});
});

test('a blocked title refresh cannot hold the Codex capture slot on later ticks', {timeout:10000}, async t => {
    const home = mkdtempSync(join(tmpdir(), 'memos-title-poll-'));
    const service = new PluginService(home, {home});
    let release!: () => void;
    const pending = new Promise<void>(resolve => { release = resolve; });
    const titles = t.mock.method(service, 'refreshSessionTitles', () => pending);
    const reads = t.mock.method(service.codex, 'flush', async () => false);
    t.after(async () => { release(); await service.stop(); rmSync(home,{recursive:true,force:true}); });
    service.start();
    await t.waitFor(() => assert.equal(titles.mock.callCount(), 1), {timeout:4000});
    const initial = reads.mock.callCount();
    await t.waitFor(() => {
        assert.ok(reads.mock.callCount() > initial);
        assert.ok(service.runtimeDiagnostics().active.some(task => task.operation.endsWith('titles') && task.ageMs >= 2000));
    }, {timeout:4500});
    assert.equal(titles.mock.callCount(), 1);
    assert.equal(service.runtimeHealth().capture, 'ok', 'title maintenance is not an Agent capture');
});


test('slow readers keep FIFO progress for later sources without extending interactive deadlines', async t => {
    const home = mkdtempSync(join(tmpdir(), 'memos-poll-fairness-'));
    const service = new PluginService(home, {home});
    t.after(async () => { await service.stop(); rmSync(home,{recursive:true,force:true}); });
    let release!: () => void;
    const blocked = new Promise<void>(resolve => { release = resolve; });
    const first = t.mock.method(service.claude, 'flush', () => blocked);
    const second = t.mock.method(service.cursor, 'flush', () => blocked);
    const later = t.mock.method(service.history, 'flushWorkBuddy', async () => {});
    try {
        service['pollSources']();
        await t.waitFor(() => assert.equal(second.mock.callCount(), 1));
        await Promise.all([
            delay(350),
            assert.rejects(service.io.run('projects', async () => assert.fail('interactive read ran late')), {code:'IO_BUSY'}),
        ]);
        service['pollSources']();
        assert.equal(first.mock.callCount(), 1);
        assert.equal(second.mock.callCount(), 1);
        assert.equal(later.mock.callCount(), 0);
        assert.equal(service.runtimeDiagnostics().rejected, 1, 'only the interactive request should expire');
    } finally { release(); }
    await t.waitFor(() => assert.equal(later.mock.callCount(), 1));
});

test('a failed Codex assignment refresh cannot prevent other Agents from polling', async t => {
    const home = mkdtempSync(join(tmpdir(), 'memos-poll-assignment-'));
    const service = new PluginService(home, {home});
    t.after(async () => { await service.stop(); rmSync(home,{recursive:true,force:true}); });
    const assignment = t.mock.method(service.store, 'syncCodexAssignments', () => { throw new Error('assignment failed'); });
    const prime = t.mock.method(service.prime, 'flush', async () => {});
    const copilot = t.mock.method(service.copilot, 'flush', async () => {});
    const codex = t.mock.method(service.codex, 'flush', async () => false);
    service.start();
    await t.waitFor(() => assert.ok(assignment.mock.callCount() >= 2), {timeout:4000});
    assert.ok(prime.mock.callCount() >= 2 && copilot.mock.callCount() >= 2);
    assert.equal(codex.mock.callCount(), 0, 'do not capture against a failed assignment');
    assignment.mock.restore();
    await t.waitFor(() => assert.ok(codex.mock.callCount() >= 1), {timeout:3000});
});
