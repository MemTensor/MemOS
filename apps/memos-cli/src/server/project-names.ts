import type { FileIO } from './file-io.ts';
import { isDeepStrictEqual } from 'node:util';
import { listInstalledAgents } from '../adapters/installer.ts';
import { discoverProjectCatalog, type Project } from '../adapters/projects.ts';
import type { Store } from '../storage/store.ts';

/** Local project labels are independent of transcript capture and session titles. */
export class ProjectNames {
    private readonly store: Store;
    private readonly io: FileIO;
    private readonly report: (error: unknown) => void;
    private readonly catalogs = new Map<string, Project[]>();
    private readonly pending = new Map<string, Promise<Project[] | undefined>>();
    private nextRefresh = 0;
    private remaining: string[] = [];
    private refreshing?: Promise<void>;
    private closed = false;
    revision = 0;

    constructor(store: Store, io: FileIO, report: (error: unknown) => void) {
        this.store = store;
        this.io = io;
        this.report = report;
    }

    close() { this.closed = true; }
    invalidate(agentType: string) { this.catalogs.delete(agentType); }
    cachedName(agentType: string, root: string) {
        return this.catalogs.get(agentType)?.find(project => project.root === root)?.name;
    }

    refreshIfDue() {
        const now = Date.now();
        if (this.closed || this.refreshing || now < this.nextRefresh || !this.io.canScan) return;
        this.nextRefresh = now + 30_000;
        return this.refreshing = this.refresh().catch(this.report).finally(() => { this.refreshing = undefined; });
    }

    async refresh() {
        if (!this.remaining.length) {
            const agents = await this.io.run('installations', () => listInstalledAgents({ home: this.store.home }));
            this.remaining = agents.map(agent => agent.agentId);
        }
        while (!this.closed && this.remaining.length) {
            // Resume on the next idle tick without restarting at the first Agent.
            if (!this.io.canScan) {
                this.nextRefresh = 0;
                return;
            }
            await this.catalog(this.remaining.shift()!, true).catch(this.report);
        }
    }

    catalog(agentType: string, refresh = false): Promise<Project[] | undefined> {
        const pending = this.pending.get(agentType);
        if (pending) { this.io.coalesced++; return pending; }
        const cached = this.catalogs.get(agentType);
        if (cached && !refresh && agentType !== 'codex-cli') return Promise.resolve(cached);
        const loading = this.io.run('catalog', () => this.read(agentType)).finally(() => this.pending.delete(agentType));
        this.pending.set(agentType, loading);
        return loading;
    }

    private async read(agentType: string) {
        const previous = this.catalogs.get(agentType);
        const catalog: Project[] | undefined = agentType === 'codex-cli'
            ? this.store.codexProjects.list()?.map(project => ({ name: project.name, root: project.root, hostProjectId: project.id }))
            : await discoverProjectCatalog(agentType, { home: this.store.home });
        // An unavailable catalog differs from a successful, explicitly empty snapshot.
        if (!catalog || this.closed) return previous;
        if (previous && catalog.some(project => !project.name)) {
            const names = new Map(previous.map(project => [project.workspaceKey ?? project.root, project.name]));
            for (const project of catalog) project.name ||= names.get(project.workspaceKey ?? project.root) ?? '';
        }
        const named = catalog.filter(project => project.name && !project.bindingUnavailable && !project.workspaceFile);
        if (named.length) this.store.memory.syncProjectNames(agentType, named);
        if (!isDeepStrictEqual(previous, catalog)) {
            this.catalogs.set(agentType, catalog);
            this.revision++;
        }
        return catalog;
    }
}
