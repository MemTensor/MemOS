import childProcess, { type ChildProcess } from 'node:child_process';
import { Admission } from '../runtime/admission.ts';
import { FileBusy, FileIO, stalledReadMs } from './file-io.ts';

export type SearchRead = { id: number; lookup: 'turn' | 'directory' | 'initialization'; session: string; turn?: string };
type Evidence = { cwd: string; startedAt?: string };
type Reply = { probe: boolean } | { id: number; started?: boolean; progress?: boolean; failed?: boolean; result?: Evidence | string };

// A generation owns a single serialized source cache. Admission tracks the actual
// read through its reply or process exit, independently of the caller's budget.
class ReaderProcess {
    private readonly child: ChildProcess;
    readonly exited: Promise<void>;
    private readonly io: FileIO;
    private readonly pool = new Admission(1);
    private interrupt = new AbortController();
    private probe?: (ok: boolean) => void;
    private ready = Promise.resolve(false);
    private verified = false;
    private next = 0;
    private active?: {
        id: number; signal: AbortSignal; lastProgress?: number;
        finish: (reply?: Exclude<Reply, {probe: boolean}>) => void;
    };
    private stopping = false;
    replacing = false;

    constructor(roots: string[], directory: string) {
        this.child = childProcess.fork(new URL('./codex-search-reader-child.ts', import.meta.url), [], {
            execArgv: [], stdio: ['ignore', 'ignore', 'ignore', 'ipc'],
            env: process.platform === 'win32' ? { SystemRoot: process.env.SystemRoot } : {},
        });
        this.io = new FileIO(path => {
            const check = new Promise<boolean>(resolve => {
                this.probe = resolve;
                this.send({ probe: path });
            });
            if (!this.verified) this.ready = check;
            return check.then(ok => { if (!ok) throw new FileBusy(); });
        });
        this.exited = new Promise(resolve => {
            const ended = () => {
                this.io.close();
                this.interrupt.abort(new FileBusy());
                this.probe?.(false);
                this.active?.finish();
                resolve();
            };
            this.child.once('exit', ended);
            this.child.on('error', () => {
                // A failed spawn has no PID and never emits exit.
                if (!this.child.pid) ended();
                else this.stop();
            });
        });
        this.child.on('message', (reply: Reply) => {
            if ('probe' in reply) {
                this.verified ||= reply.probe;
                this.probe?.(reply.probe);
                this.probe = undefined;
                return;
            }
            const current = this.active;
            if (!current || current.id !== reply.id) return;
            if (reply.started || reply.progress) current.lastProgress = performance.now();
            else current.finish(reply);
        });
        this.send({ roots });
        this.io.tick(directory);
    }

    private send(message: SearchRead | {roots: string[]} | {probe: string}) {
        this.child.send(message, error => { if (error) this.stop(); });
    }

    stop() {
        if (this.stopping) return;
        this.stopping = true;
        this.interrupt.abort(new FileBusy(this.io.probeStalled));
        // This process only reads. Native file calls can block graceful shutdown.
        this.child.kill('SIGKILL');
    }

    tick(directory: string) {
        if (this.stopping) return;
        this.io.tick(directory);
        if (!this.io.probeStalled) return;
        this.interrupt.abort(new FileBusy(true));
        const current = this.active;
        if (current?.signal.aborted && current.lastProgress !== undefined &&
            performance.now() - current.lastProgress >= stalledReadMs) {
            this.replacing = true;
            this.stop();
        }
    }

    async request<T>(read: Omit<SearchRead,'id'>, signal: AbortSignal): Promise<T | undefined> {
        if (this.stopping || this.io.probeStalled) throw new FileBusy(true);
        if (this.interrupt.signal.aborted) this.interrupt = new AbortController();
        const wait = AbortSignal.any([signal, this.interrupt.signal]);
        if (wait.aborted) throw new FileBusy();
        return new Promise<T | undefined>((resolve, reject) => {
            const cancel = () => reject(wait.reason instanceof FileBusy ? wait.reason : new FileBusy());
            wait.addEventListener('abort', cancel, { once: true });
            this.pool.run(wait, async () => {
                if (!await this.ready) throw new FileBusy();
                wait.throwIfAborted();
                if (this.io.probeStalled) throw new FileBusy(true);
                const id = ++this.next;
                return new Promise<T | undefined>((complete, fail) => {
                    this.active = { id, signal, finish: reply => {
                        this.active = undefined;
                        if (!reply || reply.failed) fail(new FileBusy());
                        else complete(reply.result as T | undefined);
                    } };
                    this.send({ ...read, id });
                });
            }).then(resolve, error => reject(error instanceof FileBusy ? error : new FileBusy()))
                .finally(() => wait.removeEventListener('abort', cancel));
        });
    }
}

export class CodexSearchReader {
    private readonly roots: string[];
    private readonly directory: string;
    private reader?: ReaderProcess;
    private closed = false;
    constructor(roots: string[], directory: string) {
        this.roots = roots;
        this.directory = directory;
    }
    private start() {
        let reader: ReaderProcess;
        try { reader = this.reader = new ReaderProcess(this.roots, this.directory); }
        catch { return; }
        void reader.exited.then(() => {
            if (this.reader !== reader) return;
            this.reader = undefined;
            if (reader.replacing && !this.closed) this.start();
        });
        return reader;
    }
    tick() { this.reader?.tick(this.directory); }
    close(): Promise<void> | undefined {
        this.closed = true;
        this.reader?.stop();
        return this.reader?.exited;
    }
    private async request<T>(read: Omit<SearchRead,'id'>, signal: AbortSignal) {
        if (this.closed || signal.aborted) throw new FileBusy();
        const reader = this.reader ?? this.start();
        if (!reader) throw new FileBusy();
        return reader.request<T>(read, signal);
    }
    toolTurn(session: string, turn: string, signal: AbortSignal) {
        return this.request<Evidence>({ lookup: 'turn', session, turn }, signal);
    }
    sessionDirectory(session: string, signal: AbortSignal) {
        return this.request<string>({ lookup: 'directory', session }, signal);
    }
    initializationStart(session: string, turn: string | undefined, signal: AbortSignal) {
        return this.request<string>({ lookup: 'initialization', session, turn }, signal);
    }
}
