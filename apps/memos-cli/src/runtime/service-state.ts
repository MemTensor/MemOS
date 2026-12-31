import { spawnSync } from 'node:child_process';
import { setTimeout as pause } from 'node:timers/promises';
import { retryAfter } from '../cloud/client.ts';
import { lstatSync, readFileSync, mkdirSync, writeFileSync, linkSync, unlinkSync } from 'node:fs';
import { randomUUID } from 'node:crypto';
import { join } from 'node:path';
import { defaultDataDir } from '../config/config.ts';
import { LOCAL_API_VERSION } from './revision.ts';
import { viewerAssets, maxViewerAssetBytes, validViewerAsset } from './viewer-assets.ts';
export const runtimeInstanceId = randomUUID();
export type FileIOState = 'unknown' | 'ok' | 'busy' | 'degraded' | 'stalled' | 'recovering';
export { pause };
export interface Endpoint { url: string; pid: number; instanceId?: string }
export interface Health { service?: string; apiVersion?: number; supportedApiVersions?: number[]; runtimeRevision?: string; pid?: number; state?: string;
    instanceId?: string; capabilities?: { viewer?: string; fileIO?: FileIOState; oldestPendingMs?: number; reason?: string; capture?: string; upload?: string } }
export interface Running { url: string; health: Health; saved?: Endpoint | null }
export function localUrl(value: string) {
    const url = new URL(value);
    if (!['127.0.0.1', 'localhost'].includes(url.hostname) || url.protocol !== 'http:' || url.username || url.password)
        throw new Error('The local service must use a loopback HTTP URL');
    return url.origin;
}
export function endpoint(): Endpoint | null {
    try {
        const path = join(defaultDataDir(), 'service.json'), info = lstatSync(path);
        if (!info.isFile() || info.size > 4096 || (process.getuid && info.uid !== process.getuid())) return null;
        return JSON.parse(readFileSync(path, 'utf8')) as Endpoint;
    }
    catch { return null; }
}
export function rememberedUrl(): string | undefined {
    const saved = endpoint()?.url;
    if (saved) return saved;
    try { return localUrl(JSON.parse(readFileSync(join(defaultDataDir(), 'service.address.json'), 'utf8')).url); }
    catch { return undefined; }
}
export async function running(timeout: number | AbortSignal = 2000): Promise<Running | null> {
    try {
        const saved = endpoint();
        const value = process.env.MEMOS_PM_URL || saved?.url;
        if (!value) return null;
        // Capture uses synchronous SQLite; allow a bounded busy cycle before treating the service as unavailable.
        const url = localUrl(value), health = await probeHealth(url, timeout);
        return { url, health, saved };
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
        if (lockOwnerAlive(pid)) throw Object.assign(new Error('部署清理正在进行，暂不启动项目记忆服务。'), {code:'RESET_LOCKED'});
    } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
    }
}
interface StartupOwner { pid: number; token: string; url?: string }
/** Publish a complete owner record atomically, including the endpoint needed after a crashed restart. */
export async function withStartupLock<T>(work: (previousUrl?: string) => Promise<T>, attempts = 300): Promise<T> {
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
        for (let attempt = 0; attempt < attempts; attempt++) {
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
    try {
        const path = join(defaultDataDir(), 'service.startup.lock'), info = lstatSync(path);
        if (!info.isFile() || info.size > 4096) return true;
        const owner = JSON.parse(readFileSync(path,'utf8'));
        return Number.isSafeInteger(owner.pid) && owner.pid > 1 && alive(owner.pid);
    }
    catch { return false; }
}
export function requireCompatible(value: Running): string {
    if (!compatible(value)) throw new Error('Local service protocol is incompatible; reload the Agent plugin or deploy the current service. The running service was not replaced.');
    if (value.health.state && value.health.state !== 'ready') throw new Error('The local service is upgrading; retry shortly');
    return value.url;
}

/** A Viewer probe never starts a service, follows redirects, or writes application data. */
export async function probeHealth(base: string, timeout: number | AbortSignal): Promise<Health> {
    const signal = typeof timeout === 'number' ? AbortSignal.timeout(timeout) : timeout;
    const response = await fetch(localUrl(base) + '/api/health', { redirect: 'error', signal });
    if (!response.ok) throw new Error('SERVICE_UNAVAILABLE');
    const health = await response.json() as Health;
    if (health?.service !== 'memos-project-memory-plugin') throw new Error('SERVICE_OWNERSHIP_UNKNOWN');
    return health;
}

// Read-only checks also support legacy endpoints. Never use this weaker check to stop a process.
export function matchesEndpoint(value: Running): boolean {
    if (process.env.MEMOS_PM_URL) return true;
    const { saved, health } = value;
    if (saved?.instanceId || health.instanceId) return ownsInstance(value);
    return !!saved && saved.url === value.url && Number.isSafeInteger(saved.pid) && saved.pid > 1 && saved.pid === health.pid;
}

export function ownsInstance(value: Running): boolean {
    if (process.env.MEMOS_PM_URL) return false;
    const { saved, health } = value, id = health.instanceId;
    if (!saved || !Number.isSafeInteger(saved.pid) || saved.pid <= 1 || saved.pid > 0x7fffffff
        || saved.pid === process.pid || saved.pid !== health.pid || saved.url !== value.url
        || typeof id !== 'string' || !/^[a-f0-9-]{36}$/i.test(id) || id !== saved.instanceId) return false;
    try {
        const lock = join(defaultDataDir(), 'service.lock'), info = lstatSync(lock);
        if (!info.isFile() || info.size > 4096 || (process.getuid && info.uid !== process.getuid())) return false;
        return Number(readFileSync(lock, 'utf8')) === saved.pid && alive(saved.pid);
    } catch { return false; }
}

export function supportedNode() {
    const [major,minor] = process.versions.node.split('.').map(Number);
    return major! > 24 || major === 24 && minor! >= 12;
}

export class ProbeError extends Error {
    readonly code: 'VIEWER_ASSET_INVALID' | 'VIEWER_UNAVAILABLE' | 'PROBE_TIMEOUT';
    constructor(code: ProbeError['code'], path?: string) {
        super(path ? code + ' ' + path : code);
        this.code = code;
    }
}

export function remaining(deadline: number) {
    const ms = deadline - Date.now();
    if (ms <= 0) throw new ProbeError('PROBE_TIMEOUT');
    return ms;
}

export async function probeViewer(base: string, health: Health, deadline: number, progress?: (message: string) => void) {
    const url = localUrl(base);
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(remaining(deadline))]);
    async function asset(name: string) {
        const path = name === 'index.html' ? '/' : '/' + name;
        const request = () => fetch(url + path, {redirect:'manual', signal});
        let response = await request();
        // Only a completed 503 is retried. A timed-out read may still occupy a file worker.
        if (response.status === 503) {
            const wait = retryAfter(response) ?? 100;
            if (Date.now() + wait < deadline) {
                progress?.('Viewer 暂忙，正在重试。');
                progress = undefined;
                await response.body?.cancel();
                await pause(wait, undefined, {signal});
                response = await request();
            }
        }
        if (response.status !== 200) throw new ProbeError('VIEWER_UNAVAILABLE', path);
        const type = response.headers.get('content-type')?.split(';')[0]?.trim().toLowerCase();
        const version = response.headers.get('x-memos-runtime-revision');
        const expected = name.endsWith('.js') ? ['text/javascript','application/javascript']
            : [name.endsWith('.css') ? 'text/css' : 'text/html'];
        const length = response.headers.get('content-length');
        const invalid = () => new ProbeError('VIEWER_ASSET_INVALID', path);
        if (!expected.includes(type ?? '') || (version && version !== health.runtimeRevision)
            || (health.instanceId && !version) || Number(length) > maxViewerAssetBytes) throw invalid();
        const reader = response.body?.getReader();
        if (!reader) throw invalid();
        const decoder = new TextDecoder();
        let bytes = 0, content = '';
        for (;;) {
            const part = await reader.read();
            if (part.done) break;
            bytes += part.value.byteLength;
            if (bytes > maxViewerAssetBytes) throw invalid();
            content += decoder.decode(part.value, {stream:true});
        }
        content += decoder.decode();
        if (!validViewerAsset(name,content) || (length && !response.headers.has('content-encoding') && bytes !== Number(length))) throw invalid();
        return content;
    }
    try {
        const page = await asset(viewerAssets[0]);
        const files = viewerAssets.slice(1).filter(name => health.instanceId || name === 'app.js' || page.includes(name));
        // Older releases do not advertise asset versions. Follow their known module imports too.
        const load = async () => {
            while (files.length) {
                const name = files.shift()!;
                const body = await asset(name);
                if (!health.instanceId && name === 'app.js') {
                    for (const dep of viewerAssets.slice(1))
                        if (dep !== name && !page.includes(dep) && body.includes(dep)) files.push(dep);
                }
            }
        };
        await Promise.all([load(),load()]);
    } catch (error) {
        if (signal.aborted) throw new ProbeError('PROBE_TIMEOUT');
        if (error instanceof ProbeError) throw error;
        throw new ProbeError('VIEWER_UNAVAILABLE');
    } finally { controller.abort(); }
}
