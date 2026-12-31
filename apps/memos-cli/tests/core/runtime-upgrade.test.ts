import { viewerBrowser } from '../helpers/viewer-browser.ts';
import test from 'node:test';
import assert from 'node:assert/strict';
import { cp, mkdir, mkdtemp, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import { readFileSync, existsSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { execFile, spawn } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import { once } from 'node:events';
import { createServer } from 'node:http';
import { DatabaseSync } from 'node:sqlite';
import { Configuration } from '../../src/config/config.ts';
import { Store, configureAgent, reply } from '../helpers/configured-service.ts';

const exec = promisify(execFile), repository = fileURLToPath(new URL('../../', import.meta.url));
const pause = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));
async function until<T>(read: () => T | Promise<T>, message: string, limit = 20000): Promise<NonNullable<T>> {
    const end = Date.now() + limit;
    while (Date.now() < end) { const value = await read(); if (value) return value as NonNullable<T>; await pause(50); }
    throw new Error(message);
}

test('real managed upgrades drain upload receipts, restore Viewer on the same port, and roll back failed releases', { timeout: 120000 }, async t => {
    const root = await mkdtemp(join(tmpdir(), 'pm-upgrade-'));
    const data = join(root, 'data'), home = join(root, 'home'), projectRoot = join(root, 'project');
    await mkdir(data); await mkdir(home); await mkdir(projectRoot);
    for (const name of ['src', 'viewer', 'skills']) await cp(join(repository, name), join(root, name), { recursive: true });
    await cp(join(repository, 'package.json'), join(root, 'package.json'));
    await symlink(join(repository, 'node_modules'), join(root, 'node_modules'), 'dir');
    const env = { PATH: process.env.PATH, HOME: home, CODEX_HOME: join(home, '.codex'), MEMOS_PM_DATA_DIR: data };
    const endpoint = () => JSON.parse(readFileSync(join(data, 'service.json'), 'utf8')) as {url: string; pid: number};
    let releaseUpload: (() => void) | undefined;
    let holdUpload = false;
    const uploads: any[] = [];
    const cloud = createServer(async (req, res) => {
        let text = ''; for await (const part of req) text += part;
        const body = JSON.parse(text || '{}');
        res.setHeader('Content-Type', 'application/json');
        if (req.url?.endsWith('/add/message')) {
            uploads.push(body);
            if (holdUpload) { holdUpload = false; await new Promise<void>(resolve => { releaseUpload = resolve; }); }
            res.end(JSON.stringify({ code: 0, data: { success: true, task_id: 'fixture-task-' + uploads.length } }));
        } else if (req.url?.endsWith('/list/space')) res.end(JSON.stringify({ code: 0, data: [{ space_id: 'fixture-space' }] }));
        else if (req.url?.endsWith('/get/memory')) res.end(JSON.stringify({ code: 0, data: { topic_detail_list: [], memories: [] } }));
        else res.end(JSON.stringify({ success: true, data: [] }));
    });
    cloud.listen(0, '127.0.0.1'); await once(cloud, 'listening');
    const address = cloud.address(); assert.ok(address && typeof address !== 'string');
    let closeBrowser: (() => Promise<void>) | undefined;
    let stopResident: (() => void) | undefined;
    t.after(async () => {
        releaseUpload?.();
        // Chrome writes into the fixture until it exits. Close clients before removing their files.
        stopResident?.();
        await closeBrowser?.();
        if (existsSync(join(data, 'service.json'))) {
            try { process.kill(endpoint().pid, 'SIGTERM'); } catch { }
            await until(() => !existsSync(join(data, 'service.json')), 'fixture backend did not exit');
        }
        cloud.closeAllConnections(); await new Promise<void>(resolve => cloud.close(() => resolve()));
        await rm(root, { recursive: true, force: true });
    });
    const config = new Configuration(data, { home, env: {} });
    config.update({ baseUrl: `http://127.0.0.1:${address.port}/openmem/v1`, apiKey: 'fixture', authMode: 'none' });
    configureAgent(home, 'qwen-code');
    const store = new Store(join(data, 'memory.sqlite'), config, home);
    const project = store.bindProject('Upgrade fixture', projectRoot, 'fixture-space', config.value.baseUrl, 'qwen-code');
    store.setSpaceDomains(config.value.baseUrl, 'fixture-space', ['编程']);
    store.close();
    const build = () => exec(process.execPath, [join(repository, 'scripts/build.mjs')], { cwd: root, env, timeout: 30000 });
    const manage = async (mode: string) => JSON.parse((await exec(process.execPath, [join(root, 'dist/runtime/manage.js'), mode], { cwd: root, env, timeout: 60000 })).stdout);
    const rows = (sql: string) => {
        const db = new DatabaseSync(join(data, 'memory.sqlite'), { readOnly: true });
        try { return db.prepare(sql).all(); } finally { db.close(); }
    };
    await build();
    const a = await manage('ensure');
    const browser = process.env.VIEWER_TEST_CHROME ? await viewerBrowser(process.env.VIEWER_TEST_CHROME, root, a.url) : undefined;
    if (browser) closeBrowser = () => browser.close();
    const ready = `document.querySelector('#local-status')?.textContent === '运行正常'
        && document.querySelector('#connection')?.textContent === '已配置'
        && document.querySelector('#metrics')?.children.length > 0`;
    if (browser) {
        await until(() => browser.evaluate("document.querySelector('#project-list')?.textContent.includes('Upgrade fixture')"), 'Viewer did not load the bound project');
        await browser.evaluate(`document.querySelector('[data-page="overview"]').click(); true`);
        await until(() => browser.evaluate(ready), 'Viewer did not load the configured overview in Chrome');
    }
    const pageIdentity = await browser?.evaluate('performance.timeOrigin');
    assert.equal(endpoint().pid, a.pid);
    for (const path of ['/', '/app.js', '/view.js', '/i18n.js', '/style.css']) assert.equal((await fetch(a.url + path)).status, 200);
    const post = async (body: unknown) => {
        const response = await fetch(a.url + '/api/events', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
        assert.equal(response.status, 200, await response.text());
    };
    const record = async (id: string) => {
        const event = { agentType: 'qwen-code', nativeSessionId: 'upgrade-fixture', cwd: projectRoot, turnKey: id };
        const timestamp = new Date().toISOString();
        await post({ ...event, event: 'turn-start', records: [{ sourceId: id, raw: { role: 'user', content: id, timestamp } }] });
        await post({ ...event, event: 'turn-end', records: reply(id,timestamp) });
        return timestamp;
    };
    const firstTime = await record('before-upgrade');
    await until(() => rows("SELECT * FROM batch_deliveries WHERE status='accepted'").length === 1, 'automatic first upload was not accepted').catch(error => {
        for (const table of ['sessions','turns','traces','batches','batch_deliveries','diagnostics']) t.diagnostic(JSON.stringify({ table, rows: rows('SELECT * FROM '+table+' LIMIT 3') }));
        t.diagnostic(readFileSync(join(data,'service.log'),'utf8')); throw error;
    });
    assert.equal(uploads[0].messages[0].chat_time, firstTime);
    assert.equal(rows('SELECT objectId FROM bindings')[0].objectId, project.scopeId);
    await build();
    assert.equal((await manage('upgrade')).pid, a.pid, 'same-content build must not restart service');

    // Keep the same client process and loaded modules alive across publication and upgrade.
    const resident = spawn(process.execPath, ['--input-type=module', '-e', `
import {ensureService} from ${JSON.stringify(new URL('file://' + join(root, 'dist/adapters/_shared/client.js')).href)};
import {createInterface} from 'node:readline';
for await (const line of createInterface({input:process.stdin})) { try { console.log(await ensureService()); } catch(e) { console.log('ERROR:'+e.message); } }
`], { env, stdio: ['pipe', 'pipe', 'pipe'] });
    stopResident = () => { resident.kill(); };
    const ask = async () => { const result = once(resident.stdout, 'data'); resident.stdin.write('connect\n'); return String((await result)[0]).trim(); };
    assert.equal(await ask(), a.url);
    await writeFile(join(root, 'viewer/upgrade-marker.txt'), 'version-b');
    // A user-facing asset change participates in the complete release identity.
    await writeFile(join(root, 'viewer/style.css'), (await readFile(join(root, 'viewer/style.css'), 'utf8')) + '\n/* upgrade fixture */\n');
    await build();
    assert.equal(await ask(), a.url, 'publishing disk files must not terminate a healthy backend');
    assert.equal(endpoint().pid, a.pid);
    holdUpload = true;
    await record('during-upgrade');
    await until(() => !!releaseUpload, 'in-flight upload did not reach fixture cloud');
    const upgrading = manage('upgrade');
    // Prove the old backend waits for the cloud receipt rather than aborting it.
    await pause(500); assert.equal(endpoint().pid, a.pid);
    if (browser) {
        await browser.evaluate("document.querySelector('#refresh').click(); true");
        await until(() => browser.evaluate("document.querySelector('#local-status').textContent === '本地服务连接失败' && document.querySelector('#local-status').classList.contains('warning')"), 'Viewer did not observe the upgrade interruption');
    }
    releaseUpload!();
    const b = await upgrading;
    assert.notEqual(b.pid, a.pid); assert.equal(b.url, a.url); assert.notEqual(b.revision, a.revision);
    assert.equal(await ask(), a.url);
    if (browser) {
        await until(() => browser.evaluate(ready), 'Viewer did not reconnect after upgrade');
        assert.equal(await browser.evaluate('performance.timeOrigin'), pageIdentity, 'Viewer should recover without reloading the browser document');
    }
    assert.equal(endpoint().pid, b.pid, 'resident client must not replace the newer backend');
    assert.equal((await fetch(a.url + '/api/health')).status, 200);
    assert.match(await (await fetch(a.url + '/style.css')).text(), /upgrade fixture/);
    assert.equal(rows("SELECT * FROM batch_deliveries WHERE status='accepted'").length, 2);
    assert.equal(rows("SELECT * FROM batch_deliveries WHERE status IN ('sending','blocked')").length, 0);
    await record('after-upgrade');
    await until(() => rows("SELECT * FROM batch_deliveries WHERE status='accepted'").length === 3, 'automatic upload did not resume after upgrade');
    assert.deepEqual(uploads.map(item => item.messages[0].content), ['before-upgrade', 'during-upgrade', 'after-upgrade']);

    const originalMain = await readFile(join(root, 'src/runtime/main.ts'), 'utf8');
    // Disk preflight passes, but the candidate fails to serve Viewer assets before activation.
    await writeFile(join(root, 'src/runtime/main.ts'), originalMain + `
        import { ServerResponse } from 'node:http';
        const send = ServerResponse.prototype.writeHead;
        ServerResponse.prototype.writeHead = function (status, ...args) {
            return send.call(this, this.req.url === '/app.js' ? 503 : status, ...args);
        };
    `);
    await build();
    await assert.rejects(manage('upgrade'), /previous release restored.*VIEWER_UNAVAILABLE/);
    assert.equal((await (await fetch(b.url+'/api/health')).json() as any).runtimeRevision, b.revision);
    assert.equal((await fetch(b.url+'/app.js')).status, 200);
    const beforeFailure = endpoint();
    await writeFile(join(root, 'src/runtime/main.ts'), "throw new Error('fixture startup failure');\n");
    await build();
    await assert.rejects(manage('upgrade'), /previous release restored/);
    const restored = endpoint(); assert.equal(restored.url, b.url); assert.notEqual(restored.pid, beforeFailure.pid);
    const health = await (await fetch(b.url + '/api/health')).json() as any;
    assert.equal(health.runtimeRevision, b.revision);
    assert.equal(JSON.parse(await readFile(join(root, 'dist/current.json'), 'utf8')).current, b.revision);
    assert.equal(await ask(), a.url);
    await record('after-rollback');
    await until(() => rows("SELECT * FROM batch_deliveries WHERE status='accepted'").length === 4, 'automatic upload did not resume after rollback');
    assert.equal(uploads.length, 4, 'known accepted batches must never be resent');
    assert.equal((await fetch(b.url + '/app.js')).status, 200);
    // A resident old client delegates cold starts to the currently selected disk launcher.
    process.kill(restored.pid, 'SIGTERM');
    await until(() => !existsSync(join(data, 'service.json')), 'backend did not stop for cold-start test');
    const [residentUrl, one, two] = await Promise.all([ask(), manage('ensure'), manage('ensure')]);
    assert.equal(residentUrl, a.url); assert.equal(one.pid, two.pid); assert.equal(endpoint().pid, one.pid);
    assert.notEqual(one.pid, restored.pid);
    assert.equal((await (await fetch(a.url + '/api/health')).json() as any).runtimeRevision, b.revision);
    await pause(300); assert.equal(uploads.length, 4);
    await writeFile(join(root, 'src/runtime/main.ts'), originalMain);
    const revisionSource = await readFile(join(root, 'src/runtime/revision.ts'), 'utf8');
    await writeFile(join(root, 'src/runtime/revision.ts'), revisionSource.replace(/STORAGE_EPOCH = (\d+)/, (_, epoch) => 'STORAGE_EPOCH = '+(Number(epoch)+1)));
    await build();
    await assert.rejects(manage('upgrade'), /incompatible storage epoch/);
    assert.equal(endpoint().pid, one.pid, 'an incompatible storage release must not stop the healthy backend');
    t.diagnostic(JSON.stringify({ upgrades: 1, rollback: true, viewerRollback: true, samePort: b.url === a.url, uploads: uploads.length, residentClientStable: true, sourceTimestampMatched: true, browserRecovery: !!browser }));
});
