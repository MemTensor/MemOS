import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { join } from 'node:path';

/** Drive an isolated Chrome profile through its native debugging protocol, without test dependencies. */
export async function viewerBrowser(executable: string, directory: string, url: string) {
    const child = spawn(executable, ['--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
        '--disable-background-networking', '--remote-debugging-port=0', '--user-data-dir=' + join(directory, 'chrome'), 'about:blank'], { stdio: ['ignore', 'ignore', 'pipe'] });
    let output = '';
    child.stderr.on('data', data => { output = (output + data).slice(-10000); });
    let socket: WebSocket | undefined;
    try {
        const end = Date.now() + 15000;
        while (!/DevTools listening on (ws:\/\/\S+)/.test(output)) {
            if (child.exitCode !== null || Date.now() > end) throw new Error('Isolated Chrome failed to start: ' + output);
            await new Promise(resolve => setTimeout(resolve, 50));
        }
        socket = new WebSocket(output.match(/DevTools listening on (ws:\/\/\S+)/)![1]!);
        await once(socket, 'open');
        let id = 0;
        const pending = new Map<number, { resolve: (value: any) => void; reject: (error: Error) => void; timer: NodeJS.Timeout }>();
        socket.addEventListener('message', event => {
            const message = JSON.parse(String(event.data)), work = pending.get(message.id);
            if (!work) return;
            pending.delete(message.id); clearTimeout(work.timer);
            if (message.error) work.reject(new Error(JSON.stringify(message.error))); else work.resolve(message.result);
        });
        const call = (method: string, params: object = {}, sessionId?: string): Promise<any> => new Promise((resolve, reject) => {
            const key = ++id;
            const timer = setTimeout(() => { pending.delete(key); reject(new Error('Chrome command timed out: ' + method)); }, 15000);
            pending.set(key, { resolve, reject, timer }); socket!.send(JSON.stringify({ id: key, method, params, sessionId }));
        });
        const target = await call('Target.createTarget', { url });
        const session = await call('Target.attachToTarget', { targetId: target.targetId, flatten: true });
        return {
            async evaluate(expression: string) {
                const result = await call('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true }, session.sessionId);
                if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails));
                return result.result.value;
            },
            async screenshot() {
                const image = await call('Page.captureScreenshot', { format: 'png' }, session.sessionId);
                return Buffer.from(image.data, 'base64');
            },
            async close() {
                socket!.close(); child.kill('SIGTERM');
                for (let i = 0; i < 60 && child.exitCode === null && child.signalCode === null; i++) await new Promise(resolve => setTimeout(resolve, 50));
                if (child.exitCode === null && child.signalCode === null) { child.kill('SIGKILL'); await once(child, 'exit'); }
            },
        };
    } catch (error) { socket?.close(); child.kill('SIGTERM'); throw error; }
}
