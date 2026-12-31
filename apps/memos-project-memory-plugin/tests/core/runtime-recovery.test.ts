import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { cp, mkdir, mkdtemp, readFile, readdir, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { setTimeout as pause } from 'node:timers/promises';
import { LOCAL_API_VERSION } from '../../src/runtime/revision.ts';
import { manageService } from '../../src/runtime/manage.ts';
import { probeViewer } from '../../src/runtime/service-state.ts';
import { isCliCommand } from '../../src/cli/personal.ts';

const exec = promisify(execFile);
const root = fileURLToPath(new URL('../../', import.meta.url));
async function fixture(t: TestContext, isolated = false) {
    const home = await mkdtemp(join(tmpdir(), 'pm-recovery-'));
    const data = join(home, 'data'), bin = join(home, 'bin');
    await mkdir(bin);
    for (const opener of ['open', 'xdg-open']) {
        await writeFile(join(bin, opener), '#!/bin/sh\nprintf "%s" "$1" > "$HOME/opened"\n', {mode: 0o755});
    }
    const source = isolated ? join(home,'plugin') : root;
    if (isolated) {
        await mkdir(source);
        for (const name of ['src','viewer','package.json']) await cp(join(root,name),join(source,name),{recursive:true});
        await symlink(join(root,'node_modules'),join(source,'node_modules'),'junction');
        // Pin the release as installed packages do. Only the copy's on-disk Viewer will change.
        await writeFile(join(source,'release.json'),JSON.stringify({revision:'a'.repeat(64)}));
    }
    const env = { HOME:home, USERPROFILE:home, PATH:bin, MEMOS_PM_DATA_DIR:data, MEMOS_PM_PORT:'0' };
    const command = async (name: string, args: string[], options: NodeJS.ProcessEnv = {}) => {
        try {
            return { code:0, ...await exec(process.execPath, [join(source,'src',name+'.ts'), ...args], {env:{...env,...options}, timeout:25000}) };
        } catch (e) {
            const error = e as { code:number; stdout:string; stderr:string };
            if (typeof error.code !== 'number') throw e;
            return error;
        }
    };
    t.after(async () => {
        const file = join(data,'service.json');
        if (existsSync(file)) {
            const {pid}=JSON.parse(readFileSync(file,'utf8'));
            if (pid>1 && pid!==process.pid) {try {process.kill(pid,'SIGTERM');} catch {}}
            for (let i=0;i<120 && existsSync(file);i++) await pause(50);
        }
        await rm(home, {force:true,recursive:true});
    });
    const cli = (...args: string[]) => command('cli/index',args);
    return { home, data, cli, command, source };
}

test('doctor never starts a service or edits data, and local management is not an Agent shell command', async t => {
    const f = await fixture(t);
    assert.equal(isCliCommand(['restart']),false);
    assert.equal(isCliCommand(['doctor']),false);
    const result = await f.cli('doctor','--json');
    assert.equal(result.code,2,result.stderr + result.stdout);
    assert.equal(JSON.parse(result.stdout).canRestart,false);
    assert.equal(existsSync(f.data),false);
    assert.match((await f.cli('--help')).stdout,/memos doctor/);
    assert.notEqual((await f.cli('restart','--force')).code,0);
    assert.equal(existsSync(f.data),false);
});

test('Viewer checks real bodies even on legacy services, refuses damaged scripts and never follows redirects', { skip:process.platform === 'win32' }, async t => {
    const f = await fixture(t);
    const seen:string[]=[];
    let failure='html';
    const server = createServer((req,res)=>{
        seen.push(req.url!);
        if (req.url==='/api/health') return res.end(JSON.stringify({service:'memos-project-memory-plugin',
            pid:process.pid, apiVersion:LOCAL_API_VERSION, state:'ready', runtimeRevision:'legacy'}));
        if (req.url==='/') { res.setHeader('Content-Type','text/html'); return res.end('<!DOCTYPE html><script src="/app.js"></script>'); }
        if (req.url==='/app.js' && failure==='redirect') { res.writeHead(302,{Location:'/trap'}); return res.end(); }
        res.setHeader('Content-Type',req.url?.endsWith('.css') ? 'text/css' : 'text/javascript');
        return res.end(req.url==='/app.js' && failure==='html' ? '<html>broken</html>' : '/* fixture */');
    });
    server.listen(0,'127.0.0.1'); await once(server,'listening');
    t.after(()=>{server.closeAllConnections(); server.close();});
    const address=server.address(); assert.ok(address && typeof address!=='string');
    const env={MEMOS_PM_URL:'http://127.0.0.1:'+address.port};
    for (failure of ['html','redirect']) {
        const failed=await f.command('runtime/open',[],env);
        assert.notEqual(failed.code,0,failed.stdout);
        assert.match(failed.stderr,/memos doctor/);
        assert.equal(existsSync(join(f.home,'opened')),false);
    }
    assert.ok(seen.includes('/app.js') && !seen.includes('/trap'));
    const external=await f.command('cli/index',['restart'],env);
    assert.notEqual(external.code,0);
    assert.match(external.stderr,/MEMOS_PM_URL/);
    const damaged=await f.command('cli/index',['doctor','--json'],env);
    assert.equal(damaged.code,1);
    assert.equal(JSON.parse(damaged.stdout).canRestart,false);
    const invalid=await f.command('cli/index',['doctor','--json'],{MEMOS_PM_URL:'http://example.invalid'});
    assert.equal(invalid.code,3);
    failure='';
    assert.equal((await f.command('runtime/open',[],env)).code,0);
    assert.equal((await f.command('cli/index',['doctor','--json'],env)).code,0);
    assert.equal(existsSync(f.data),false);
    await mkdir(f.data);
    const file=join(f.data,'service.json');
    await writeFile(file,JSON.stringify({url:env.MEMOS_PM_URL,pid:process.pid}));
    try {
        assert.equal((await f.command('runtime/open',[])).code,0,'legacy records have no instance ID');
        assert.equal((await f.cli('doctor','--json')).code,0);
    } finally { await rm(file); }
});

test('Viewer retries only an explicit 503 within the shared deadline and distinguishes invalid content', async t => {
    const f = await fixture(t);
    let target = '/', failures = 1, requests = 0;
    const server = createServer((req, res) => {
        if (req.url === '/api/health') return res.end(JSON.stringify({
            service:'memos-project-memory-plugin', apiVersion:LOCAL_API_VERSION, state:'ready',
        }));
        if (req.url === target && ++requests <= failures) {
            res.writeHead(503, {'Retry-After': failures === Infinity ? '60' : '0'});
            return res.end('unavailable');
        }
        if (req.url === '/') {
            res.setHeader('Content-Type','text/html');
            return res.end('<script src="/app.js"></script>');
        }
        res.setHeader('Content-Type','text/javascript');
        res.end(failures < 0 ? '<html>broken</html>' : '/* script */');
    });
    server.listen(0,'127.0.0.1'); await once(server,'listening');
    t.after(() => { server.closeAllConnections(); server.close(); });
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    const env = {MEMOS_PM_URL:'http://127.0.0.1:'+address.port};
    const diagnose = async () => JSON.parse((await f.command('cli/index',['doctor','--json'],env)).stdout);
    assert.equal((await diagnose()).code,'OK');
    assert.equal(requests,2);
    target = '/app.js';
    for (const [count, expected, attempts] of [[1,'OK',2],[2,'VIEWER_UNAVAILABLE',2],
        [Infinity,'VIEWER_UNAVAILABLE',1],[-1,'VIEWER_ASSET_INVALID',1]] as const) {
        failures = count; requests = 0;
        const report = await diagnose();
        assert.equal(report.code,expected);
        assert.equal(requests,attempts);
        if (count === 2) assert.match(report.action,/重试/);
    }
    if (process.platform !== 'win32') {
        failures = 1; requests = 0;
        const opened = await f.command('runtime/open',[],env);
        assert.equal(opened.code,0);
        assert.match(opened.stderr,/暂忙.*重试/);
        assert.equal(requests,2);
        assert.doesNotMatch((await f.command('runtime/open',[],env)).stderr,/暂忙/);
    }
});

test('Viewer refuses a mismatched managed PID or instance before opening the browser', {skip:process.platform==='win32'}, async t => {
    const f=await fixture(t);
    assert.equal((await f.command('runtime/manage',['ensure'])).code,0);
    const file=join(f.data,'service.json');
    const saved=await readFile(file,'utf8'), original=JSON.parse(saved);
    for (const mismatch of [{pid:process.pid},{instanceId:'ee1c8369-0bce-4b56-9ecd-eb5b487996ce'}]) {
        await writeFile(file,JSON.stringify({...original,...mismatch}));
        try {
            const opened=await f.command('runtime/open',[]);
            assert.notEqual(opened.code,0);
            assert.match(opened.stderr,/SERVICE_OWNERSHIP_UNKNOWN/);
            assert.equal(existsSync(join(f.home,'opened')),false);
        } finally { await writeFile(file,saved); }
    }
    assert.equal((await f.command('runtime/open',[])).code,0);
});

test('doctor distinguishes a damaged on-disk release from a healthy cached Viewer and a repair lock', async t => {
    const f=await fixture(t,true);
    const start=await f.command('runtime/manage',['ensure']);
    assert.equal(start.code,0,start.stderr);
    const {url,pid}=JSON.parse(start.stdout);
    const script=join(f.source,'viewer','app.js'), original=await readFile(script,'utf8');
    await writeFile(script,'<html>broken</html>');
    assert.equal(await (await fetch(url+'/app.js')).text(),original);
    const bad=await f.cli('doctor','--json'), report=JSON.parse(bad.stdout);
    assert.equal(bad.code,1,bad.stdout);
    assert.equal(report.code,'VIEWER_ASSET_INVALID');
    assert.equal(report.canRestart,false);
    assert.equal(report.checks.find((item:{module:string})=>item.module==='viewer').code,'OK');
    assert.notEqual((await f.cli('restart')).code,0);
    assert.equal((await (await fetch(url+'/api/health')).json() as {pid:number}).pid,pid);
    await writeFile(script,original);
    await writeFile(join(f.data,'repair.lock'),String(process.pid));
    const locked=await f.cli('doctor','--json'), lock=JSON.parse(locked.stdout);
    assert.equal(locked.code,1,locked.stdout);
    assert.equal(lock.code,'REPAIR_LOCKED');
    assert.equal(lock.canRestart,false);
});

test('doctor reports an active reset only when it can verify a live lock owner', async t => {
    const f=await fixture(t);
    const started=await f.command('runtime/manage',['ensure']);
    assert.equal(started.code,0,started.stderr);
    const {url,pid}=JSON.parse(started.stdout);
    const lock=join(f.data,'pm-tool-reset.lock');
    await mkdir(lock);
    const unknown=await f.cli('doctor','--json');
    assert.equal(JSON.parse(unknown.stdout).code,'RESTART_NOT_SAFE');
    assert.equal(JSON.parse(unknown.stdout).canRestart,false);
    assert.notEqual((await f.cli('restart')).code,0);
    await rm(lock,{recursive:true});
    await writeFile(lock,String(process.pid));
    const active=await f.cli('doctor','--json');
    assert.equal(JSON.parse(active.stdout).code,'RESET_LOCKED');
    assert.equal(JSON.parse(active.stdout).canRestart,false);
    assert.equal((await (await fetch(url+'/api/health')).json() as {pid:number}).pid,pid);
});

test('unreadable and stalled Viewer files refuse restart without diagnosing corrupt content', async t => {
    const f=await fixture(t,true);
    const started=await f.command('runtime/manage',['ensure']);
    assert.equal(started.code,0,started.stderr);
    const {url,pid}=JSON.parse(started.stdout);
    const fault=join(f.home,'read-fault.mjs');
    await writeFile(fault,`
        import fs from 'node:fs/promises';
        import { syncBuiltinESMExports } from 'node:module';
        const open = fs.open;
        fs.open = async (path,...args) => {
            if (!String(path).endsWith('/viewer/app.js')) return open(path,...args);
            if (process.env.SLOW_READ) return new Promise(()=>{});
            throw Object.assign(new Error('access denied'), {code:'EACCES'});
        };
        syncBuiltinESMExports();
    `);
    for (const code of ['VIEWER_UNAVAILABLE','PROBE_TIMEOUT']) {
        const env={NODE_OPTIONS:'--import='+pathToFileURL(fault).href,SLOW_READ:code==='PROBE_TIMEOUT'?'1':''};
        const result=await f.command('cli/index',['doctor','--json'],env);
        assert.equal(result.code,1,result.stdout);
        const report=JSON.parse(result.stdout);
        assert.equal(report.code,code);
        assert.equal(report.canRestart,false);
        assert.equal(report.checks.find((c:{module:string})=>c.module==='viewer').code,'OK');
        assert.notEqual((await f.command('cli/index',['restart'],env)).code,0);
        assert.equal((await (await fetch(url+'/api/health')).json() as {pid:number}).pid,pid);
    }
});

async function viewerReadFault(home: string, failures: number) {
    const hook = join(home,'viewer-fault.mjs');
    await writeFile(hook,`
        import fs from 'node:fs/promises';
        import { syncBuiltinESMExports } from 'node:module';
        const open = fs.open;
        let failures = ${failures};
        if (process.env.MEMOS_PM_MANAGED_START) {
            fs.open = async (path,...args) => {
                if (String(path).endsWith('/viewer/app.js') && failures-- > 0) throw Object.assign(new Error('denied'),{code:'EACCES'});
                return open(path,...args);
            };
            syncBuiltinESMExports();
        }
    `);
    return {NODE_OPTIONS:'--import='+pathToFileURL(hook).href};
}

test('Viewer waits for the native cooldown on cold start and restart', {skip:process.platform==='win32'}, async t => {
    const f = await fixture(t);
    const env = await viewerReadFault(f.home, 2);
    const opened = await f.command('runtime/open',[],env);
    assert.equal(opened.code,0,opened.stderr);
    assert.match(opened.stderr,/暂忙.*重试/);
    const restarted = await f.command('cli/index',['restart'],env);
    assert.equal(restarted.code,0,restarted.stderr);
    assert.match(restarted.stderr,/暂忙.*重试/);
    assert.equal(JSON.parse((await f.cli('doctor','--json')).stdout).code,'OK');
});

test('restart keeps the same-version core ready when only the new Viewer cannot preload', async t => {
    const f = await fixture(t);
    const initial = JSON.parse((await f.command('runtime/manage',['ensure'])).stdout);
    const result = await f.command('cli/index',['restart'],await viewerReadFault(f.home, Infinity));
    assert.equal(result.code,1);
    assert.match(result.stderr,/VIEWER_UNAVAILABLE/);
    assert.match(result.stderr,/采集/);
    assert.doesNotMatch(result.stdout,/Viewer http/);
    const {url,pid} = JSON.parse(await readFile(join(f.data,'service.json'),'utf8'));
    assert.equal(url,initial.url);
    assert.notEqual(pid,initial.pid);
    const health = await (await fetch(url+'/api/health')).json();
    assert.equal(health.state,'ready');
    assert.equal(health.runtimeRevision,initial.revision);
    assert.equal(health.capabilities.viewer,'unavailable');
    assert.equal((await fetch(url+'/api/config')).status,200);
    assert.equal((await fetch(url+'/')).status,503);
    const diagnosis = JSON.parse((await f.cli('doctor','--json')).stdout);
    assert.equal(diagnosis.code,'VIEWER_UNAVAILABLE');
    assert.equal(diagnosis.canRestart,true);
    assert.match(diagnosis.action,/采集/);
    assert.equal((await f.cli('restart')).code,0);
    assert.equal((await fetch(url+'/app.js')).status,200);
    assert.equal((await f.cli('doctor','--json')).code,0);
});

test('a restart arriving during Viewer verification joins the activated instance', async t => {
    const f = await fixture(t);
    assert.equal((await f.command('runtime/manage',['ensure'])).code,0);
    const hook = join(f.home,'hold-viewer.mjs');
    await writeFile(hook,`
        import { writeFileSync, existsSync } from 'node:fs';
        import { setTimeout as delay } from 'node:timers/promises';
        const request = globalThis.fetch;
        globalThis.fetch = async (url, options) => {
            if (new URL(url).pathname === '/') {
                writeFileSync(process.env.HOME+'/probing','');
                while (!existsSync(process.env.HOME+'/resume')) await delay(20,undefined,{signal:options.signal});
            }
            return request(url,options);
        };
    `);
    const first = f.command('cli/index',['restart'],{NODE_OPTIONS:'--import='+pathToFileURL(hook).href});
    await t.waitFor(() => assert.ok(existsSync(join(f.home,'probing'))), {timeout:8000});
    const locked = existsSync(join(f.data,'service.startup.lock'));
    const second = f.cli('restart');
    await t.waitFor(async () => {
        const owners = (await readdir(f.data)).filter(name => name.startsWith('.service-startup-'));
        assert.equal(owners.length,2);
    }, {timeout:3500});
    await writeFile(join(f.home,'resume'),'');
    const results = await Promise.all([first,second]);
    assert.ok(locked);
    const {pid} = JSON.parse(await readFile(join(f.data,'service.json'),'utf8'));
    for (const result of results) {
        assert.equal(result.code,0,result.stderr);
        assert.ok(result.stdout.includes('PID '+pid),result.stdout);
    }
    assert.doesNotMatch(results[1]!.stderr,/正在停止旧实例/);
});

test('restart recovers once when the replacement exits before activation', async t => {
    const f = await fixture(t);
    const initial = JSON.parse((await f.command('runtime/manage',['ensure'])).stdout);
    const hook = join(f.home,'fail-once.mjs');
    await writeFile(hook,`
        import { existsSync, writeFileSync } from 'node:fs';
        const marker = process.env.HOME+'/first-start';
        if (process.env.MEMOS_PM_MANAGED_START && !existsSync(marker)) {
            writeFileSync(marker,'failed');
            process.exit(1);
        }
    `);
    const result = await f.command('cli/index',['restart'],{NODE_OPTIONS:'--import='+pathToFileURL(hook).href});
    assert.equal(result.code,0,result.stderr);
    assert.ok(existsSync(join(f.home,'first-start')));
    const {url,pid} = JSON.parse(await readFile(join(f.data,'service.json'),'utf8'));
    assert.equal(url,initial.url);
    assert.notEqual(pid,initial.pid);
    assert.equal((await f.cli('doctor','--json')).code,0);
});

test('same-version restart serializes callers, preserves endpoint and refuses mismatched instance identity', {timeout:60000}, async t => {
    const f=await fixture(t);
    const file=join(f.data,'service.json');
    const endpoint=()=>JSON.parse(readFileSync(file,'utf8')) as {pid:number;url:string;instanceId:string};
    const started=await f.command('runtime/manage',['ensure']);
    assert.equal(started.code,0,started.stderr);
    const initial=endpoint();

    assert.ok(initial.instanceId);
    const healthy=await f.cli('doctor','--json');
    assert.equal(healthy.code,0,healthy.stdout);
    assert.equal(JSON.parse(healthy.stdout).canRestart,true);
    await writeFile(file,JSON.stringify({...initial,instanceId:'wrong-instance'}));
    assert.notEqual((await f.cli('restart')).code,0);
    assert.equal(endpoint().pid,initial.pid);
    assert.equal((await f.cli('doctor','--json')).code,3);
    await writeFile(file,JSON.stringify(initial));
    const repair=join(f.data,'repair.lock');
    await writeFile(repair,String(process.pid));
    assert.notEqual((await f.cli('restart')).code,0);
    assert.equal(endpoint().pid,initial.pid);
    await rm(repair);
    // A record replaced after preflight must still stop the signal from being sent.
    const previous=process.env.MEMOS_PM_DATA_DIR;
    process.env.MEMOS_PM_DATA_DIR=f.data;
    try {
        await assert.rejects(manageService('restart',undefined,() => {
            writeFileSync(file,JSON.stringify({...initial,instanceId:'replaced'}));
        }),/SERVICE_OWNERSHIP_UNKNOWN/);
        assert.equal((await (await fetch(initial.url+'/api/health')).json() as {pid:number}).pid,initial.pid);
    } finally {
        if (previous===undefined) delete process.env.MEMOS_PM_DATA_DIR;
        else process.env.MEMOS_PM_DATA_DIR=previous;
        await writeFile(file,JSON.stringify(initial));
    }
    const marker=join(f.data,'keep.txt');
    await writeFile(marker,'retained');
    const results=await Promise.all(Array.from({length:5},()=>f.cli('restart')));
    for (const result of results) assert.equal(result.code,0,result.stderr);
    const current=endpoint();
    assert.notEqual(current.pid,initial.pid);
    assert.notEqual(current.instanceId,initial.instanceId);
    assert.equal(current.url,initial.url);
    assert.ok(results.every(result=>result.stdout.includes('PID '+current.pid)));
    assert.equal(results.filter(result=>result.stderr.includes('正在停止旧实例')).length,1);
    assert.equal(await readFile(marker,'utf8'),'retained');
    assert.ok(!(await readdir(f.data)).some(name=>name.startsWith('upgrade-')));
});


test('Viewer rejects a mismatched release and a stalled response body within the shared deadline', async t => {
    let stuck=false, requests=0;
    const server=createServer((_req,res)=>{
        requests++;
        res.writeHead(200,{'Content-Type':'text/html','X-MemOS-Runtime-Revision':stuck?'current':'other'});
        res.write('<script src="/app.js"></script>');
        if (!stuck) res.end();
    });
    server.listen(0,'127.0.0.1'); await once(server,'listening');
    t.after(()=>{server.closeAllConnections(); server.close();});
    const address=server.address(); assert.ok(address && typeof address!=='string');
    const probe=()=>probeViewer('http://127.0.0.1:'+address.port,{runtimeRevision:'current'},Date.now()+500);
    await assert.rejects(probeViewer('http://127.0.0.1:'+address.port,{},Date.now()),{code:'PROBE_TIMEOUT'});
    assert.equal(requests,0);
    await assert.rejects(probe(),{code:'VIEWER_ASSET_INVALID'});
    stuck=true;
    await assert.rejects(probe(),{code:'PROBE_TIMEOUT'});
    assert.equal(requests,2);
});
