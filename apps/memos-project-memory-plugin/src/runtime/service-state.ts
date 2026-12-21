import { readFileSync, mkdirSync, writeFileSync, linkSync, unlinkSync } from 'node:fs';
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
interface StartupOwner { pid: number; token: string; url?: string }
/** Publish a complete owner record atomically, including the endpoint needed after a crashed restart. */
export async function withStartupLock<T>(work: (previousUrl?: string) => Promise<T>): Promise<T> {
    const directory = defaultDataDir();
    mkdirSync(directory, { recursive: true, mode: 0o700 });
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
        return await work(previousUrl);
    } finally {
        process.removeListener('exit', release);
        release();
    }
}

export function managedAlive(): boolean {
    try {
        const pid = Number(readFileSync(join(defaultDataDir(), 'service.lock'), 'utf8'));
        return Number.isSafeInteger(pid) && pid > 1 && alive(pid);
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
