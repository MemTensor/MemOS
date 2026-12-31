import { spawn } from 'node:child_process';
import { ensureService } from '../adapters/_shared/client.ts';
import { endpoint, localUrl, managedAlive, matchesEndpoint, pause, probeHealth, probeViewer, remaining, requireCompatible, startupActive, ProbeError, type Health } from './service-state.ts';

async function viewer() {
    const progress = (message: string) => { process.stderr.write(message + '\n'); };
    let deadline = Date.now() + 4800;
    const external = process.env.MEMOS_PM_URL;
    let saved = external ? null : endpoint();
    const existing = external || saved?.url;
    let url = existing && (external || !startupActive()) ? localUrl(existing) : undefined;
    let health: Health | undefined;
    if (url) {
        try { health = await probeHealth(url, Math.min(2000, remaining(deadline))); }
        catch (error) {
            if (error instanceof Error && error.message === 'SERVICE_OWNERSHIP_UNKNOWN') throw error;
            if (external || managedAlive()) {
                progress('本地服务暂忙，正在重试。');
                await pause(100);
                health = await probeHealth(url, remaining(deadline));
            }
        }
    }
    if (!url || !health) {
        // A cold start or managed upgrade has a separate lifecycle budget.
        progress('正在等待本地服务启动或完成升级。若 Viewer 暂忙，将在时限内重试一次。');
        url = await ensureService();
        saved = endpoint();
        deadline = Date.now()+4800;
        health = await probeHealth(url,remaining(deadline));
    }
    const current = { url, health, saved };
    if (!matchesEndpoint(current)) throw new Error('SERVICE_OWNERSHIP_UNKNOWN');
    requireCompatible(current);
    await probeViewer(url,health,deadline,progress);
    return current;
}

try {
    const { url,health } = await viewer();
    const state = health.capabilities?.fileIO;
    if (state && !['ok','unknown'].includes(state)) process.stderr.write('本地文件访问受限，部分操作可能延迟。请运行 memos doctor。\n');
    process.stdout.write('MemOS 项目记忆 Viewer: ' + url + '\n');
    const command = process.platform === 'darwin' ? 'open' : process.platform === 'win32' ? 'explorer.exe' : 'xdg-open';
    const child = spawn(command,[url],{detached:true,stdio:'ignore'});
    child.on('error', () => process.stderr.write('请在浏览器打开上述地址。\n'));
    child.unref();
} catch (error) {
    const message = error instanceof Error ? error.message : '本地服务不可用';
    const action = error instanceof ProbeError && error.code !== 'VIEWER_ASSET_INVALID'
        ? '请稍后重试，若仍无法打开，请运行 memos doctor。'
        : '请运行 memos doctor 检查服务和安装资源。';
    process.stderr.write('无法打开 Viewer。' + message + '。' + action + '\n');
    process.exitCode = 1;
}
