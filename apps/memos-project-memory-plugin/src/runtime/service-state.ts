import { spawnSync } from 'node:child_process';
import { lstatSync, readFileSync, mkdirSync, writeFileSync, linkSync, unlinkSync } from 'node:fs';
import { randomUUID } from 'node:crypto';
import { join } from 'node:path';
import { defaultDataDir } from '../config/config.ts';
import { LOCAL_API_VERSION } from './revision.ts';
export const pause = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));
export interface Endpoint { url: string; pid: number }
export interface Health { service?: string; apiVersion?: number; supportedApiVersions?: number[]; runtimeRevision?: string; pid?: number; state?: string }
export interface Running { url: string; health: Health; managedPid?: number }
export function localUrl(value: string) {
    const url = new URL(value);
    if (!['127.0.0.1', 'localhost'].includes(url.hostname) || url.protocol !== 'http:')
        throw new Error('The local service must use a loopback HTTP URL');
    return url.origin;
}
export function endpoint(): Endpoint | null {
    try { return JSON.parse(readFileSync(join(defaultDataDir(), 'service.json'), 'utf8')) as Endpoint; }
    catch { return null; }
}
export function rememberedUrl(): string | undefined {
    const saved = endpoint()?.url;
    if (saved) return saved;
    try { return localUrl(JSON.parse(readFileSync(join(defaultDataDir(), 'service.address.json'), 'utf8')).url); }
    catch { return undefined; }
}
export async function running(timeout = 2000): Promise<Running | null> {
    try {
        const saved = endpoint();
        const value = process.env.MEMOS_PM_URL || saved?.url;
        if (!value) return null;
        // Capture uses synchronous SQLite; allow a bounded busy cycle before treating the service as unavailable.
        const url = localUrl(value), response = await fetch(url + '/api/health', { signal: AbortSignal.timeout(timeout) });
        const health = await response.json() as Health;
        return response.ok && health.service === 'memos-project-memory-plugin' ? { url, health, managedPid: saved?.pid } : null;
    } catch { return null; }
}
export function compatible(value: Running): boolean {
    return value.health.apiVersion === LOCAL_API_VERSION || value.health.supportedApiVersions?.includes(LOCAL_API_VERSION) === true;
}
export function alive(pid: number): boolean {
    try { process.kill(pid, 0); return true; }
    catch (error) { return (error as NodeJS.ErrnoException).code !== 'ESRCH'; }
}
// Only probe on recovery paths. A zombie still passes kill(pid, 0) until
// its parent reaps it. Missing or inconclusive ps output never authorizes takeover.
export function lockOwnerAlive(pid: number): boolean {
    if (!alive(pid)) return false;
    if (process.platform !== 'darwin' && process.platform !== 'linux') return true;
    const status = spawnSync('/bin/ps', ['-p', String(pid), '-o', 'stat='], { encoding: 'utf8', timeout: 1000 });
    return status.status !== 0 || !status.stdout.trim().startsWith('Z');
}

// New reset locks are published fully written. Give older writers a short
// grace period. Only the reset tool may replace a stale lock.
export function checkResetLock(directory: string) {
    const path = join(directory, 'pm-tool-reset.lock');
    try {
        const info = lstatSync(path);
        if (!info.isFile() || info.uid !== process.getuid?.() || info.size > 64)
            throw new Error('无法确认清理锁归属，请检查 ' + path);
        const raw = readFileSync(path, 'utf8').trim();
        const pid = Number(raw);
        if (!/^\d+$/.test(raw) || !Number.isSafeInteger(pid) || pid <= 1 || pid > 0x7fffffff) {
            if (Date.now() - info.mtimeMs >= 5000) return;
            throw new Error('清理锁尚未写入有效 PID，请在 5 秒后重试。');
        }
        if (lockOwnerAlive(pid)) throw new Error('部署清理正在进行，暂不启动项目记忆服务。');
    } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
    }
}
interface StartupOwner { pid: number; token: string; url?: string }
/** Publish a complete owner record atomically, including the endpoint needed after a crashed restart. */
export async function withStartupLock<T>(work: (previousUrl?: string) => Promise<T>): Promise<T> {
    const directory = defaultDataDir();
    mkdirSync(directory, { recursive: true, mode: 0o700 });
    checkResetLock(directory);
    const lock = join(directory, 'service.startup.lock'), token = randomUUID();
    const ownerPath = join(directory, `.service-startup-${process.pid}-${token}`);
    let acquired = false, previousUrl: string | undefined;
    const release = () => {
        try {
            const owner = JSON.parse(readFileSync(lock, 'utf8')) as StartupOwner;
            if (acquired && owner.pid === process.pid && owner.token === token) unlinkSync(lock);
        } catch { }
        try { unlinkSync(ownerPath); } catch { }
    };
    try {
        for (let attempt = 0; attempt < 300; attempt++) {
            previousUrl = rememberedUrl() ?? previousUrl;
            const owner: StartupOwner = { pid: process.pid, token, ...(previousUrl ? { url: previousUrl } : {}) };
            // Linking a prewritten file avoids exposing an empty wx-created lock to another client.
            writeFileSync(ownerPath, JSON.stringify(owner), { mode: 0o600 });
            try { linkSync(ownerPath, lock); acquired = true; break; }
            catch (error) { if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error; }
            try {
                const observed = readFileSync(lock, 'utf8'), holder = JSON.parse(observed) as StartupOwner;
                if (!Number.isSafeInteger(holder.pid) || holder.pid <= 1 || typeof holder.token !== 'string')
                    throw new Error('The project memory startup lock has invalid identity and cannot be safely taken over');
                if (!alive(holder.pid) && readFileSync(lock, 'utf8') === observed) {
                    previousUrl = holder.url ?? previousUrl;
                    unlinkSync(lock);
                    continue;
                }
            } catch (error) { if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error; }
            await pause(100);
        }
        if (!acquired) throw new Error('Another process is starting the project memory service; retry later');
        process.once('exit', release);
        checkResetLock(directory);
        return await work(previousUrl);
    } finally {
        process.removeListener('exit', release);
        release();
    }
}

export function managedAlive(): boolean {
    try {
        const pid = Number(readFileSync(join(defaultDataDir(), 'service.lock'), 'utf8'));
        return Number.isSafeInteger(pid) && pid > 1 && lockOwnerAlive(pid);
    } catch { return false; }
}
export function startupActive(): boolean {
    try { const owner = JSON.parse(readFileSync(join(defaultDataDir(), 'service.startup.lock'), 'utf8')); return Number.isSafeInteger(owner.pid) && owner.pid > 1 && alive(owner.pid); }
    catch { return false; }
}
export function requireCompatible(value: Running): string {
    if (!compatible(value)) throw new Error('Local service protocol is incompatible; reload the Agent plugin or deploy the current service. The running service was not replaced.');
    if (value.health.state && value.health.state !== 'ready') throw new Error('The local service is upgrading; retry shortly');
    return value.url;
}
