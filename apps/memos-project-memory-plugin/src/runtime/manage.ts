import { DatabaseSync } from 'node:sqlite';
import { spawn, type ChildProcess } from 'node:child_process';
import { closeSync, copyFileSync, existsSync, mkdirSync, openSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { randomUUID } from 'node:crypto';
import { adapterConfigured } from '../adapters/_shared/installation.ts';
import { defaultDataDir } from '../config/config.ts';
import { packagePath, sourceRuntime } from './paths.ts';
import { currentRuntimeRevision, STORAGE_EPOCH } from './revision.ts';
import { alive, compatible, endpoint, localUrl, managedAlive, pause, requireCompatible, rememberedUrl, running, withStartupLock, type Running } from './service-state.ts';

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
    const saved = endpoint();
    let lock: number;
    try { lock = Number(readFileSync(join(defaultDataDir(), 'service.lock'), 'utf8')); }
    catch { throw new Error('Cannot verify service ownership; the running service was not stopped'); }
    if (!saved || saved.pid !== value.managedPid || saved.pid <= 1 || saved.pid === process.pid || lock !== saved.pid
        || value.health.pid !== saved.pid || localUrl(saved.url) !== value.url)
        throw new Error('Service ownership records disagree; the running service was not stopped');
    try { process.kill(saved.pid, 'SIGTERM'); } catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ESRCH') throw error; }
    for (let i = 0; i < 400; i++) { if (!alive(saved.pid)) return; await pause(100); }
    throw new Error('The old service has not exited; its lock was retained and no replacement was started');
}
async function start(entry: string, port?: string, expectedRevision?: string): Promise<Running> {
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
        const response = await fetch(boot.url + '/api/health', { signal: AbortSignal.timeout(5000) });
        const health = await response.json();
        if (expectedRevision && health.runtimeRevision !== expectedRevision) throw new Error('Candidate service reported an unexpected release');
        if (!response.ok || health.pid !== child.pid || health.service !== 'memos-project-memory-plugin' || !compatible({ url: boot.url, health }))
            throw new Error('Candidate service failed protocol or identity verification');
        activationSent = true;
        await new Promise<void>((resolve, reject) => child.send({ type: 'activate' }, error => error ? reject(error) : resolve()));
        for (let i = 0; i < 100 && !activated; i++) { if (failure) throw failure; await pause(100); }
        if (!activated) throw failure ?? new Error('Service activation timed out');
        const confirmed = await running(5000);
        if (!confirmed || confirmed.health.pid !== child.pid || confirmed.health.state !== 'ready') throw new Error('Activated service did not pass its final health check');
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

export async function manageService(mode: 'ensure' | 'upgrade' = 'ensure', hookAgent?: string): Promise<{ url: string; pid?: number; revision?: string }> {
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
        if (existing) await stopManaged(existing);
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
            const entry = sourceRuntime ? fileURLToPath(new URL('./main.ts', import.meta.url)) : join(releasePath(target)!, 'dist/runtime/main.js');
            const ready = await start(entry, port, target);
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
        if (mode !== 'ensure' && mode !== 'upgrade') throw new Error('Expected ensure or upgrade');
        process.stdout.write(JSON.stringify(await manageService(mode, process.argv[3])) + '\n');
    } catch (error) { process.stderr.write(String(error) + '\n'); process.exitCode = 1; }
}
