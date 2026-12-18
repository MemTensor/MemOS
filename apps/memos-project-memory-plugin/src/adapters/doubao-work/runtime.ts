import { existsSync, watch, type FSWatcher } from 'node:fs';
import { basename, dirname, join, relative, sep } from 'node:path';
import type { Store } from '../../storage/store.ts';
import { isNativeInstalled } from '../_shared/native-install.ts';
import { homedir } from 'node:os';
import { getProfile } from '../registry.ts';
import { DoubaoHost } from './host.ts';
import type { CreationContext, CreationIdentity } from '../../storage/create-contexts.ts';
import { captureDoubaoTurn, doubaoChatCachePath, doubaoSessionsPath } from './capture.ts';
import { connectionError } from '../../config/config.ts';

export class DoubaoRuntime {
  private readonly store: Store;
  private readonly home?: string;
  private host?: DoubaoHost;
  private revision = 0;
  private ready?: Promise<void>;
  private closed = false;
  private watchers = new Map<string, FSWatcher>();
  private dirty = false;
  private sourcesChanged = false;
  private outcomes = new Map<string, 'complete' | 'pending' | 'inactive'>();
  private running?: Promise<void>;
  private poll?: NodeJS.Timeout;
  private initialize?: (identity: CreationIdentity) => Promise<void>;
  private observingSince = Date.now();
  private observed = new Set<string>();

  constructor(store: Store, home?: string, initialize?: (identity: CreationIdentity) => Promise<void>) { this.store = store; this.home = home; this.initialize = initialize; }

  private enabled() {
    return !this.closed && this.store.memory.all().some(scope => scope.agentType === 'doubao-work'
      && scope.enabledAt && scope.spaceIds.length && this.store.matchesConnection(scope.connectionId));
  }

  configure() { return this.ready = this.reconfigure(); }

  private async installed() {
    try { return await isNativeInstalled(getProfile('doubao-work'), {home:this.home??homedir()}); }
    catch (error) {
      if (!this.closed) this.store.diagnostic(String(error));
      return false;
    }
  }

  private async reconfigure() {
    const revision = ++this.revision;
    const installed = (this.initialize || this.enabled()) && await this.installed();
    if (this.closed || revision !== this.revision) return;
    if (!installed) { this.stop(); return; }
    this.outcomes.clear();
    this.host ??= new DoubaoHost(this.home);
    this.host.watch(this.changed);
    // On macOS an open Chromium log can grow for minutes without fs.watch
    // delivering a single event. Use the same serialized, incremental reader.
    if (process.platform === 'darwin') this.poll ??= setInterval(this.changed, 3000).unref();
    this.changed();
  }

  private stop() {
    clearInterval(this.poll); this.poll = undefined;
    this.host?.close(); this.host = undefined;
    for (const watcher of this.watchers.values()) watcher.close();
    this.watchers.clear();
    this.outcomes.clear();
  }
  close() { this.closed = true; this.stop(); }

  private sourceChanged = () => { this.sourcesChanged = true; this.changed(); };

  private changed = () => {
    if (!this.host) return;
    this.dirty = true;
    if (!this.running) this.running = this.drain().catch(error => {
      if (!this.closed) this.store.diagnostic(String(error));
    }).finally(() => { this.running = undefined; if (this.dirty) this.changed(); });
  };

  refreshSessionTitles() {
    if (!this.host) return;
    for (const session of this.store.rows("SELECT id,nativeSessionId,cwd,objectId,titleRevision FROM sessions WHERE agentType='doubao-work'")) {
      const title = this.host.sessionTitle(String(session.nativeSessionId), String(session.cwd));
      if (!title || title.version <= Number(session.titleRevision ?? -1)) continue;
      const scope = this.store.memory.forSession({agentType:'doubao-work', objectId:String(session.objectId), cwd:String(session.cwd)});
      if (scope?.root === session.cwd) this.store.setSessionTitle(String(session.id), title.name, title.version);
    }
  }

  private async current(sessionId: string, answerId: string) {
    while (!this.closed) {
      await this.ready;
      const revision = this.revision;
      const installed = await this.installed();
      if (revision !== this.revision) continue;
      if (!installed || this.closed) return;
      // An unbound project can prove its identity on demand without starting capture watchers.
      const host = this.host ??= new DoubaoHost(this.home);
      try { await host.refresh(); }
      catch (error) {
        if (!this.closed) this.store.diagnostic(String(error));
        return;
      }
      // Creating the first binding starts capture. Re-read the same native IDs if the watcher changes mid-read.
      if (revision === this.revision && host === this.host) return host.active(sessionId, answerId);
    }
  }

  async bindContext(sessionId: string, answerId: unknown) {
    if (!/^\d+$/.test(sessionId) || typeof answerId !== 'string' || !/^\d+$/.test(answerId)) return '';
    const turn = await this.current(sessionId, answerId);
    if (!turn) return '';
    const startedAt = new Date(turn.startedAt).toISOString();
    const { createContext } = this.store.creation.observe({ agentType: 'doubao-work', nativeSessionId: sessionId,
      cwd: turn.root, event: 'turn-start', nativeTurnId: turn.questionId, createdAt: startedAt }, answerId);
    const record = this.store.creation.get(createContext);
    return record?.cwd === turn.root && record.nativeTurnId === turn.questionId && record.nativeAnswerId === answerId
      && record.startedAt === startedAt ? createContext : '';
  }

  async verifies(context: CreationContext) {
    if (!context.nativeAnswerId) return false;
    const turn = await this.current(context.nativeSessionId, context.nativeAnswerId);
    if (turn?.root !== context.cwd || turn.questionId !== context.nativeTurnId || turn.startedAt !== Date.parse(context.startedAt)) return false;
    return !this.store.row(`SELECT 1 FROM sessions s JOIN tasks t ON s.taskId=t.id
      LEFT JOIN projects p ON p.id=t.projectId LEFT JOIN project_agents a ON a.id=s.objectId
      LEFT JOIN turns u ON u.sessionId=s.id AND u.nativeKey=turn_key(?) WHERE s.agentType=? AND s.nativeSessionId=?
      AND (s.cwd<>? OR p.root<>? OR (a.id IS NOT NULL AND (a.projectId IS NOT t.projectId OR a.agentType<>s.agentType))
        OR u.completedAt IS NOT NULL)`, turn.questionId, context.agentType, context.nativeSessionId, turn.root, turn.root);
  }

  private async drain() {
    while (this.dirty && this.host) {
      this.dirty = false;
      if (this.store.captureCapacity().status === 'stopped') return;
      const host = this.host, revision = this.revision;
      const retryPending = this.sourcesChanged;
      this.sourcesChanged = false;
      await host.refresh();
      if (host !== this.host) continue;
      const completed = host.completed();
      if (this.initialize && !this.store.config?.value.paused && (!this.store.config || !connectionError(this.store.config.value))) {
        const candidates = [...host.activeTurns(), ...completed.filter(turn => turn.endedAt >= this.observingSince)];
        const visible = new Set(candidates.map(turn => JSON.stringify([turn.sessionId, turn.questionId, turn.root])));
        for (const key of this.observed) if (!visible.has(key)) this.observed.delete(key);
        for (const turn of candidates) {
          if (host !== this.host || revision !== this.revision) break;
          const key = JSON.stringify([turn.sessionId, turn.questionId, turn.root]);
          if (this.observed.has(key)) continue;
          await this.initialize({ agentType: 'doubao-work', nativeSessionId: turn.sessionId, cwd: turn.root,
            event: 'turn-start', nativeTurnId: turn.questionId, createdAt: new Date(turn.startedAt).toISOString() });
          this.observed.add(key);
        }
      }
      const pending = new Set<string>();
      const retained = new Set<string>();
      for (const turn of completed) {
        if (host !== this.host || revision !== this.revision) break;
        const key = JSON.stringify(turn);
        retained.add(key);
        let result = this.outcomes.get(key);
        // A final journal write can trail the end event without waking the
        // directory watcher. Bound retries for old, permanently partial journals.
        if (!result || (result === 'pending' && (retryPending || Date.now() - turn.endedAt < 15_000))) {
          result = await captureDoubaoTurn(this.store, turn, this.home, async () => {
            if (host !== this.host || revision !== this.revision || !await this.installed()) return false;
            await host.refresh();
            return host === this.host && revision === this.revision && host.completed(turn.sessionId).some(current =>
              current.sessionId === turn.sessionId && current.answerId === turn.answerId && current.questionId === turn.questionId
              && current.startedAt === turn.startedAt && current.root === turn.root && current.endedAt === turn.endedAt);
          });
          if (host !== this.host || revision !== this.revision) break;
          this.outcomes.set(key, result);
        }
        if (result === 'pending') {
          pending.add(join(doubaoSessionsPath(this.home), turn.sessionId));
          pending.add(doubaoChatCachePath(this.home));
        }
      }
      if (host !== this.host || revision !== this.revision) continue;
      for (const [key, result] of this.outcomes) {
        if (retained.has(key)) continue;
        if (result === 'pending') this.store.diagnostic('豆包待采集轮次的宿主证据已缺失或发生冲突');
        this.outcomes.delete(key);
      }
      this.watchPending(pending);
    }
  }

  // Observe only the sources a completed turn is waiting for. Arm before the second
  // read so a final write between the first read and watch registration is visible.
  private watchPending(paths: Set<string>) {
    const wanted = new Set<string>();
    for (const path of paths) {
      let target = path;
      while (!existsSync(target) && dirname(target) !== target) target = dirname(target);
      const next = relative(target,path).split(sep)[0];
      const key = JSON.stringify([target,next]);
      wanted.add(key);
      if (this.watchers.has(key)) continue;
      try {
        const watcher = watch(target, {persistent:false, recursive:!next}, (event, file) => {
          if (!file || (next ? file === next : event === 'rename' || /^(assignment\.md|trajectory\.jsonl|.*\.(ldb|log|sst))$/.test(basename(file)))) this.sourceChanged();
        });
        watcher.on('error', () => { watcher.close(); this.watchers.delete(key); this.sourceChanged(); });
        this.watchers.set(key,watcher);
        this.sourceChanged();
      } catch { /* A concurrent directory move will also wake the host watcher. */ }
    }
    for (const [key, watcher] of this.watchers) if (!wanted.has(key)) { watcher.close(); this.watchers.delete(key); }
  }
}
