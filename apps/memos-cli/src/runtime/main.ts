import { mkdirSync, writeFileSync, readFileSync, existsSync, unlinkSync, renameSync } from 'node:fs';
import { join } from 'node:path';
import { defaultDataDir } from '../config/config.ts';
import { checkResetLock, lockOwnerAlive, runtimeInstanceId } from './service-state.ts';
import { PluginService } from '../server/service.ts';
import { createLocalServer } from '../server/http.ts';
const directory = defaultDataDir();
mkdirSync(directory, { recursive: true, mode: 0o700 });
const repairLock = join(directory, 'repair.lock');
function checkRepairLock() {
    if (!existsSync(repairLock)) return;
    const pid = Number(readFileSync(repairLock, 'utf8'));
    if (!Number.isSafeInteger(pid) || pid <= 0) {
        process.stderr.write('修复锁尚未写入有效 PID，请稍后重试。\n'); process.exit(1);
    }
    let alive = false;
    try { process.kill(pid, 0); alive = true; }
    catch (error) { alive = (error as NodeJS.ErrnoException).code !== 'ESRCH'; }
    if (alive) { process.stderr.write('Codex 轨迹修复正在进行，请完成后启动服务。\n'); process.exit(1); }
    unlinkSync(repairLock);
}
checkRepairLock();
checkResetLock(directory);
const lock = join(directory, 'service.lock'), endpoint = join(directory, 'service.json');
const cleanup = () => {
    try { if (JSON.parse(readFileSync(endpoint, 'utf8')).pid === process.pid) unlinkSync(endpoint); } catch { }
    try { if (Number(readFileSync(lock, 'utf8')) === process.pid) unlinkSync(lock); } catch { }
};
if (existsSync(lock)) {
    const pid = Number(readFileSync(lock, 'utf8'));
    // An empty service lock may still be in the process of being written.
    if (pid === 0 || (Number.isSafeInteger(pid) && pid > 0 && pid <= 0x7fffffff && lockOwnerAlive(pid))) process.exit(0);
    unlinkSync(lock);
}
try {
    writeFileSync(lock, String(process.pid), { flag: 'wx', mode: 0o600 });
}
catch {
    process.exit(0);
}
process.on('exit', cleanup);
// Pair with the repair command's check after acquiring repair.lock.
checkRepairLock();
checkResetLock(directory);
let state = process.env.MEMOS_PM_MANAGED_START === '1' && process.send ? 'starting' : 'ready';
const service = new PluginService(directory), server = createLocalServer(service, () => state);
server.listen(Number(process.env.MEMOS_PM_PORT ?? 0), '127.0.0.1', () => {
    const address = server.address();
    if (!address || typeof address === 'string')
        throw new Error('No local address');
    const url = `http://127.0.0.1:${address.port}`;
    const activate = () => {
        if (state === 'draining') return;
        state = 'ready';
        const temporary = endpoint + '.' + process.pid;
        writeFileSync(temporary, JSON.stringify({ url, pid: process.pid, instanceId:runtimeInstanceId }), { mode: 0o600 });
        const addressPath = join(directory, 'service.address.json');
        writeFileSync(addressPath + '.' + process.pid, JSON.stringify({ url }), { mode: 0o600 });
        renameSync(addressPath + '.' + process.pid, addressPath);
        renameSync(temporary, endpoint);
        process.stdout.write(`MemOS 项目记忆 Viewer: ${url}\n`);
        service.start();
        process.send?.({ type: 'activated' });
    };
    if (state === 'starting') {
        process.send?.({ type: 'ready', url, pid: process.pid });
        process.on('message', message => { if ((message as { type?: string }).type === 'activate' && state === 'starting') activate(); });
        process.on('disconnect', () => { if (state === 'starting') close(); });
    } else activate();
});
const close = () => {
    if (state === 'draining') return;
    state = 'draining';
    service.beginDrain();
    // Keep both timers live while native readers exit. process.exit() itself can
    // block in Worker::JoinThread after firing the exit handlers and dropping the lock.
    const abort = setTimeout(() => {
        process.stderr.write('MemOS shutdown: still draining after 30s, aborting requests\n');
        service.cloud.close(); service.personal.close(); server.closeAllConnections();
    }, 30000);
    const deadline = setTimeout(() => {
        process.stderr.write('MemOS shutdown deadline exceeded after 35s, terminating this runtime\n');
        // Leave ownership records intact. A subsequent start verifies that the owner died.
        process.kill(process.pid, 'SIGKILL');
    }, 35000);
    void server.waitForTransfers(2500).then(() => {
        const drained = new Promise<void>(resolve => server.close(() => resolve()));
        server.closeIdleConnections();
        return service.stop(drained, true);
    }).then(() => {
        clearTimeout(abort); clearTimeout(deadline);
        process.exit(0);
    }, error => {
        process.stderr.write(`MemOS shutdown failed: ${String(error)}\n`);
        process.exitCode = 1;
    });
};
server.on('error', close);
process.on('SIGTERM', close);
process.on('SIGINT', close);
