import { sidebarProject } from '../adapters/_shared/sidebar-project.ts';
import { realpathSync } from 'node:fs';
import { isAbsolute, resolve } from 'node:path';

import { connectionError } from '../config/config.ts';
import type { Store } from './store.ts';

// ChatGPT sidebar projects can share a folder while keeping separate Space bindings.
export function directoryKey(root: string, projectId?: string) {
    if (projectId && sidebarProject(projectId)) return projectId;
    if (!isAbsolute(root)) return;
    try { return realpathSync(root); } catch { return resolve(root); }
}

export class DirectoryBindings {
    private readonly store: Store;

    constructor(store: Store) { this.store = store; }

    // Resolve ties using only full host roots, never a workspace title or a parent prefix.
    members(root: string, projectId?: string) {
        const key = directoryKey(root, projectId);
        if (!key) return [];
        return this.store.rows(`SELECT a.id,a.agentType,a.revokedConnection,p.id AS projectId,p.root FROM project_agents a
            JOIN projects p ON p.id=a.projectId WHERE a.id IS NOT NULL AND (a.agentType<>'codex-cli' OR p.id LIKE 'codex-project:%') AND (a.agentType<>'antigravity-app' OR p.id LIKE 'antigravity-project:%')
            AND (p.root=? OR p.id=? OR EXISTS (SELECT 1 FROM bindings b WHERE b.objectId=a.id)) ORDER BY a.rowid`,
            root, projectId ?? null).filter(row => directoryKey(String(row.root), String(row.projectId)) === key);
    }

    peers(id: string) {
        const scope = this.store.memory.get(id);
        if (!scope) return [];
        return this.members(scope.root, scope.projectId).flatMap(member => {
            const peer = String(member.id);
            if (peer === id || member.revokedConnection != null) return [];
            const binding = this.store.binding(peer);
            if (binding && !this.store.matchesConnection(binding.connectionId)) return [];
            return [peer];
        });
    }

    includesDoubao(id: string) {
        return [id, ...this.peers(id)].some(peer => this.store.memory.get(peer)?.agentType === 'doubao-work');
    }

    conflict(ids: string[]) {
        const sets = new Set<string>();
        for (const id of ids) {
            const state = this.store.binding(id);
            if (state?.spaceIds.length && this.store.matchesConnection(state.connectionId))
                sets.add(JSON.stringify([...state.spaceIds].sort()));
        }
        return sets.size > 1;
    }

    // Each Agent keeps its own capture window and delivery receipts. Inheriting a
    // directory setting never starts a scan of that Agent's historical conversations.
    inherit(id: string, trigger?: { start: string; session: string; turn?: string }) {
        const store = this.store;
        if (!store.config || connectionError(store.config.value)) return;
        const current = store.binding(id);
        if (current?.spaceIds.length || current?.status === 'creating' || (current && !store.matchesConnection(current.connectionId))
            || store.row('SELECT 1 FROM project_agents WHERE id=? AND revokedConnection IS NOT NULL', id)
            || store.row('SELECT 1 FROM bindings WHERE objectId=? AND pendingSpaceId IS NOT NULL', id)) return;
        const owners = this.peers(id).filter(peer => store.binding(peer)?.spaceIds.length);
        if (!owners.length) return;
        const targets = store.spaces(owners[0]!);
        // Old installations can contain different sets. Never silently combine their upload destinations.
        if (this.conflict(owners)) return 'conflict';
        store.db.exec('SAVEPOINT inherit_directory');
        try {
            if (trigger) store.memory.activate(id, trigger.start);
            for (const target of targets) {
                store.bind(id, target.spaceId, store.config.value.baseUrl, target.name, true);
                if (trigger) {
                    store.db.prepare('UPDATE bindings SET captureStartsAt=? WHERE objectId=? AND spaceId=?')
                        .run(trigger.start, id, target.spaceId);
                    store.creation.grantCreation(id, target.spaceId, trigger.session, trigger.turn);
                }
            }
            store.db.exec('RELEASE inherit_directory');
            return 'joined';
        } catch (error) {
            store.db.exec('ROLLBACK TO inherit_directory; RELEASE inherit_directory');
            throw error;
        }
    }

    // Called inside the initiating operation's transaction, including at the 20-Space limit.
    attach(id: string, spaceId: string, name = '') {
        for (const peer of this.peers(id)) {
            if (this.store.row("SELECT 1 FROM bindings WHERE objectId=? AND (pendingSpaceId IS NOT NULL OR status='creating')", peer))
                throw new Error('A Space creation receipt is pending for this directory');
            this.store.bind(peer, spaceId, this.store.config!.value.baseUrl, name, true);
        }
    }

    remove(id: string, spaceId: string) {
        for (const peer of this.peers(id))
            if (this.store.binding(peer)?.spaceIds.includes(spaceId)) this.store.unbind(peer, spaceId);
        return this.store.unbind(id, spaceId);
    }
}
