import { DatabaseSync } from 'node:sqlite';
import { spawn, type ChildProcess } from 'node:child_process';
import { closeSync, copyFileSync, existsSync, mkdirSync, openSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { randomUUID } from 'node:crypto';
import { adapterConfigured } from '../adapters/_shared/installation.ts';
import { defaultDataDir } from '../config/config.ts';
import { packagePath, resourceRoot, sourceRuntime } from './paths.ts';
import { currentRuntimeRevision, STORAGE_EPOCH } from './revision.ts';
import { InvalidViewerAsset, loadViewerAssets } from './viewer-assets.ts';
import { alive, compatible, checkResetLock, ownsInstance, probeViewer, probeHealth, startupActive, supportedNode, endpoint, localUrl, managedAlive, pause, requireCompatible, rememberedUrl, running, withStartupLock, type Health, type Running, ProbeError } from './service-state.ts';

interface Release { revision: string; storageEpoch: number }
function releasePath(revision: string): string | undefined {
    if (!/^[a-f0-9]{64}$/.test(revision)) return;
    const directory = packagePath(`dist/releases/${revision}/`);
    try {
        const manifest = JSON.parse(readFileSync(join(directory, 'release.json'), 'utf8')) as Release;
        if (manifest.revision === revision && manifest.storageEpoch === STORAGE_EPOCH) return directory;
    } catch { }
}
async function stopManaged(value: Running) {
    // The endpoint may have changed while checking the release. Verify again immediately before signalling.
    const saved = endpoint();
    if (!saved || saved.pid !== value.saved?.pid) throw new Error('SERVICE_OWNERSHIP_UNKNOWN');
    if (value.health.instanceId || saved.instanceId) {
        if (!ownsInstance({...value,saved})) throw new Error('SERVICE_OWNERSHIP_UNKNOWN');
    } else {
        // An upgrade can still encounter a legacy release without an instance ID.
        const lock = Number(readFileSync(join(defaultDataDir(), 'service.lock'), 'utf8'));
        if (saved.pid <= 1 || saved.pid === process.pid || lock !== saved.pid
            || value.health.pid !== saved.pid || localUrl(saved.url) !== value.url)
            throw new Error('Service ownership records disagree; the running service was not stopped');
    }
    try { process.kill(saved.pid, 'SIGTERM'); } catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ESRCH') throw error; }
    for (let i = 0; i < 400; i++) { if (!alive(saved.pid)) return; await pause(100); }
    throw new Error('The old service has not exited; its lock was retained and no replacement was started');
}
async function start(entry: string, port: string | undefined, expectedRevision: string, mode: 'strict' | 'restart' = 'strict'): Promise<Running> {
    const directory = defaultDataDir();
    mkdirSync(directory, { recursive: true, mode: 0o700 });
    const output = openSync(join(directory, 'service.log'), 'a', 0o600);
    const child = spawn(process.execPath, [entry], { detached: true, stdio: ['ignore', output, output, 'ipc'],
        env: { ...process.env, MEMOS_PM_MANAGED_START: '1', ...(port ? { MEMOS_PM_PORT: port } : {}) } });
    closeSync(output);
    let boot: { url: string; pid: number } | undefined, activated = false, activationSent = false, failure: Error | undefined;
    child.on('error', error => { failure = error; });
    child.on('exit', (code, signal) => { failure ??= new Error(`Service exited during startup (${code ?? signal})`); });
    child.on('message', message => {
        const value = message as { type?: string; url?: string; pid?: number };
        if (value.type === 'ready' && value.url && typeof value.pid === 'number' && value.pid === child.pid) boot = { url: localUrl(value.url), pid: value.pid };
        if (value.type === 'activated') activated = true;
    });
    try {
        for (let i = 0; i < 150 && !boot; i++) { if (failure) throw failure; await pause(100); }
        if (!boot) throw failure ?? new Error('Service startup readiness timed out');
        const health = await probeHealth(boot.url,5000);
        if (health.runtimeRevision !== expectedRevision) throw new Error('Candidate service reported an unexpected release');
        if (health.pid !== child.pid || health.state !== 'starting' || !compatible({ url: boot.url, health }) || (port && port !== '0' && new URL(boot.url).port !== port))
            throw new Error('Candidate service failed protocol or identity verification');
        // A same-version restart has already passed disk preflight. Check its Viewer after activation.
        if (mode === 'strict') await probeViewer(boot.url, health, Date.now()+5000);
        activationSent = true;
        await new Promise<void>((resolve, reject) => child.send({ type: 'activate' }, error => error ? reject(error) : resolve()));
        for (let i = 0; i < 100 && !activated; i++) { if (failure) throw failure; await pause(100); }
        if (!activated) throw failure ?? new Error('Service activation timed out');
        const confirmed = await running(5000);
        if (!confirmed || confirmed.health.pid !== child.pid || confirmed.health.state !== 'ready'
            || confirmed.url !== boot.url || confirmed.health.instanceId !== health.instanceId
            || confirmed.health.runtimeRevision !== health.runtimeRevision || !compatible(confirmed)) throw new Error('Activated service did not pass its final health check');
        child.disconnect(); child.unref();
        return confirmed;
    } catch (error) {
        await discard(child);
        throw Object.assign(error instanceof Error ? error : new Error(String(error)), { activationSent });
    }
}
async function discard(child: ChildProcess) {
    if (child.exitCode === null && child.signalCode === null) child.kill('SIGTERM');
    for (let i = 0; i < 400 && child.exitCode === null && child.signalCode === null; i++) await pause(100);
    if (child.exitCode === null && child.signalCode === null) throw new Error('Failed candidate has not exited; rollback was stopped to protect SQLite');
    if (child.connected) child.disconnect();
}
function selectRelease(revision: string) {
    const path = packagePath('dist/current.json');
    const old = JSON.parse(readFileSync(path, 'utf8'));
    const temp = path + '.' + randomUUID();
    writeFileSync(temp, JSON.stringify({ current: revision, previous: old.current })); renameSync(temp, path);
}

function serviceEntry(revision: string) {
    const source = sourceRuntime && currentRuntimeRevision() === revision;
    const directory = source ? fileURLToPath(resourceRoot) : releasePath(revision);
    const entry = directory && join(directory,source ? 'src/runtime/main.ts' : 'dist/runtime/main.js');
    if (!entry || !existsSync(entry)) throw Object.assign(new Error('发布版本缺失或存储版本不兼容，请先检查安装。'), {code:'RELEASE_UNAVAILABLE'});
    return { entry, root: new URL('../../', pathToFileURL(entry)) };
}

/** Do not stop the only usable process until its pinned release has passed preflight. */
export async function preflightRestart(health: Health) {
    const revision = health.runtimeRevision;
    if (!revision || health.state !== 'ready') throw new Error('无法核验运行版本或服务正在切换。');
    const directory = defaultDataDir();
    checkResetLock(directory);
    if (existsSync(join(directory,'repair.lock')))
        throw Object.assign(new Error('检测到修复锁，请待修复结束后重试。'), {code:'REPAIR_LOCKED'});
    const release = serviceEntry(revision);
    try { await loadViewerAssets(release.root); }
    catch (cause) {
        if (cause instanceof DOMException && cause.name === 'TimeoutError')
            throw Object.assign(new Error('读取磁盘上的 Viewer 资源超时，请稍后重试。', {cause}), {code:'PROBE_TIMEOUT'});
        if (cause instanceof InvalidViewerAsset || cause instanceof SyntaxError)
            throw Object.assign(new Error('磁盘上的 Viewer 资源校验失败，请先检查安装。', {cause}), {code:'VIEWER_ASSET_INVALID'});
        throw Object.assign(new Error('无法读取磁盘上的 Viewer 资源，请检查安装和权限。', {cause}), {code:'VIEWER_UNAVAILABLE'});
    }
    return {entry:release.entry,revision};
}

async function restartResult({url, health}: Running, progress: (message: string) => void) {
    const result = {url, pid:health.pid, revision:health.runtimeRevision};
    try { await probeViewer(url, health, Date.now()+5000, progress); }
    catch (error) {
        if (!(error instanceof ProbeError)) throw error;
        const current = await running();
        if (!current || current.health.instanceId !== health.instanceId || !ownsInstance(current)) throw error;
        requireCompatible(current);
        return {...result, viewerError:error.code};
    }
    return result;
}

async function restart(progress: (message:string) => void) {
    if (process.env.MEMOS_PM_URL) throw new Error('MEMOS_PM_URL 指定的服务不允许接管，请由原管理程序重启。');
    if (!supportedNode()) throw new Error('请使用 Node.js 24.12.0 或更高版本。');
    const before = endpoint(), joining = startupActive();
    if (!before && !joining) throw new Error('没有可核验的受管服务，请运行 memos doctor。');
    return withStartupLock(async () => {
        const current = await running(4000);
        if (!current || !ownsInstance(current)) throw new Error('SERVICE_OWNERSHIP_UNKNOWN，无法确认服务归属，未停止进程。');
        requireCompatible(current);
        const {entry,revision}=await preflightRestart(current.health);
        if (joining || !before || current.health.instanceId !== before.instanceId) {
            if (before && before.pid === current.health.pid && before.instanceId !== current.health.instanceId) throw new Error('SERVICE_OWNERSHIP_UNKNOWN');
            return restartResult(current, progress);
        }
        const verified = await running(3000);
        if (!verified || verified.health.instanceId !== current.health.instanceId || verified.health.runtimeRevision !== revision
            || verified.url !== current.url || verified.health.state !== 'ready' || !compatible(verified))
            throw new Error('SERVICE_OWNERSHIP_UNKNOWN');
        checkResetLock(defaultDataDir());
        if (existsSync(join(defaultDataDir(),'repair.lock'))) throw new Error('修复进行中，未停止服务。');
        progress('正在停止旧实例并等待在途写入完成。');
        await stopManaged(verified);
        progress('正在原端口启动相同版本并验证 Viewer。');
        const launch = () => start(entry, new URL(current.url).port, revision, 'restart');
        let ready: Running;
        try { ready = await launch(); }
        catch (error) {
            // Only a discarded candidate that never received activate can be safely retried.
            if ((error as {activationSent?: boolean}).activationSent !== false || managedAlive()) throw error;
            progress('新实例未激活，正在原端口重试一次。');
            ready = await launch();
        }
        return restartResult(ready, progress);
    }, 950);
}

export async function manageService(mode: 'ensure' | 'upgrade' | 'restart' = 'ensure', hookAgent?: string, progress: (message:string) => void = () => {}): Promise<{ url: string; pid?: number; revision?: string; viewerError?: ProbeError['code'] }> {
    if (mode === 'restart') return restart(progress);
    if (process.env.MEMOS_PM_URL) {
        const value = await running(5000);
        if (!value) throw new Error('The specified local service is unavailable');
        if (mode === 'upgrade') throw new Error('An externally specified local service cannot be upgraded automatically');
        return { url: requireCompatible(value), pid: value.health.pid, revision: value.health.runtimeRevision };
    }
    return withStartupLock(async previousUrl => {
        // A reset may have finished while this hook was waiting for the startup lock.
        if (hookAgent !== undefined && !adapterConfigured(hookAgent))
            throw new Error('Hook adapter is not installed');
        const existing = await running(5000);
        const target = currentRuntimeRevision();
        if (existing && (mode === 'ensure' || existing.health.runtimeRevision === target))
            return { url: requireCompatible(existing), pid: existing.health.pid, revision: existing.health.runtimeRevision };
        if (!existing && managedAlive()) throw new Error('The managed service is still running but unresponsive; it was not replaced');
        const savedUrl = existing?.url ?? rememberedUrl() ?? previousUrl;
        const port = savedUrl ? new URL(localUrl(savedUrl)).port : process.env.MEMOS_PM_PORT;
        const rollback = existing?.health.runtimeRevision ? releasePath(existing.health.runtimeRevision) : undefined;
        // A storage epoch change requires an explicit migration, never an automatic rollback.
        const oldRevision = existing?.health.runtimeRevision;
        if (oldRevision && /^[a-f0-9]{64}$/.test(oldRevision) && !rollback)
            throw new Error('The previous release is missing or has an incompatible storage epoch; automatic upgrade was not started');
        const release = serviceEntry(target);
        if (existing) {
            await loadViewerAssets(release.root);
            await stopManaged(existing);
        }
        // Candidate initialization may migrate local files. No business work runs before activation.
        const backup = join(defaultDataDir(), 'upgrade-' + randomUUID());
        const files = ['memory.sqlite', 'config.json'];
        const saved = files.filter(name => existsSync(join(defaultDataDir(), name)));
        let candidateAttempted = false, keepBackup = false;
        try {
            mkdirSync(backup, { mode: 0o700 });
            for (const name of saved) {
                if (name === 'memory.sqlite') {
                    const db = new DatabaseSync(join(defaultDataDir(), name), { readOnly: true });
                    try { db.prepare('VACUUM INTO ?').run(join(backup, name)); } finally { db.close(); }
                } else copyFileSync(join(defaultDataDir(), name), join(backup, name));
            }
            candidateAttempted = true;
            const ready = await start(release.entry, port, target);
            return { url: ready.url, pid: ready.health.pid, revision: ready.health.runtimeRevision };
        } catch (error) {
            // start() has stopped the candidate before any rollback touches its files.
            if (managedAlive()) { keepBackup = true; throw error; }
            if (candidateAttempted && !(error as { activationSent?: boolean }).activationSent) {
                for (const name of files) {
                    if (saved.includes(name)) copyFileSync(join(backup, name), join(defaultDataDir(), name));
                    else rmSync(join(defaultDataDir(), name), { force: true });
                }
                for (const suffix of ['-wal', '-shm']) rmSync(join(defaultDataDir(), 'memory.sqlite' + suffix), { force: true });
            }
            if (rollback && oldRevision) {
                selectRelease(oldRevision);
                let restored: Running;
                try { restored = await start(join(rollback, 'dist/runtime/main.js'), port, oldRevision); }
                catch (rollbackError) { keepBackup = true; throw new Error(`Upgrade and rollback failed; local backup retained at ${backup}: ${String(error)}; ${String(rollbackError)}`); }
                throw new Error(`Service upgrade failed; previous release restored at ${restored.url}: ${String(error)}`);
            }
            throw error;
        } finally { if (!keepBackup) rmSync(backup, { recursive: true, force: true }); }
    });
}
if (import.meta.main) {
    try {
        const mode = process.argv[2] ?? 'ensure';
        if (mode !== 'ensure' && mode !== 'upgrade' && mode !== 'restart') throw new Error('Expected ensure, upgrade or restart');
        process.stdout.write(JSON.stringify(await manageService(mode, process.argv[3])) + '\n');
    } catch (error) { process.stderr.write(String(error) + '\n'); process.exitCode = 1; }
}
