import { mkdirSync, writeFileSync, readFileSync, existsSync, unlinkSync, renameSync } from 'node:fs';
import { join } from 'node:path';
import { defaultDataDir } from '../config/config.ts';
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
const lock = join(directory, 'service.lock'), endpoint = join(directory, 'service.json');
const cleanup = () => {
    try { if (JSON.parse(readFileSync(endpoint, 'utf8')).pid === process.pid) unlinkSync(endpoint); } catch { }
    try { if (Number(readFileSync(lock, 'utf8')) === process.pid) unlinkSync(lock); } catch { }
};
if (existsSync(lock)) {
    const pid = Number(readFileSync(lock, 'utf8'));
    let alive = false;
    try {
        process.kill(pid, 0);
        alive = true;
    }
    catch { }
    if (alive)
        process.exit(0);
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
let state = process.env.MEMOS_PM_MANAGED_START === '1' && process.send ? 'starting' : 'ready';
const service = new PluginService(directory), server = createLocalServer(service, () => state);
server.listen(Number(process.env.MEMOS_PM_PORT ?? 0), '127.0.0.1', () => {
    const address = server.address();
    if (!address || typeof address === 'string')
        throw new Error('No local address');
    const url = `http://127.0.0.1:${address.port}`;
    const activate = () => {
        if (closing || state === 'draining') return;
        state = 'ready';
        const temporary = endpoint + '.' + process.pid;
        writeFileSync(temporary, JSON.stringify({ url, pid: process.pid }), { mode: 0o600 });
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
let closing = false;
const close = () => {
    if (closing) return;
    closing = true;
    state = 'draining';
    // Give in-flight uploads time to persist their cloud receipts before aborting.
    const deadline = setTimeout(() => {
        service.cloud.close(); service.personal.close(); server.closeAllConnections();
        setTimeout(() => { cleanup(); process.exit(1); }, 5000).unref();
    }, 30000);
    deadline.unref();
    const drained = new Promise<void>(resolve => server.close(() => resolve()));
    server.closeIdleConnections();
    void service.stop(drained, true).finally(() => { clearTimeout(deadline); cleanup(); process.exit(0); });
};
server.on('error', close);
process.on('SIGTERM', close);
process.on('SIGINT', close);
