import { statSync } from 'node:fs';
import { homedir } from 'node:os';
import { isAbsolute, join, resolve } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { object } from '../_shared/transcript.ts';

export type CodexProject = { id: string; name: string; root: string };
const prefix = 'codex-project:';
export const codexProjectKey = (id: string) => prefix + id;
export const isCodexProjectKey = (id: string) => id.startsWith(prefix);

export function codexProjects(home?: string) {
    const path = join(home ? join(home, '.codex') : process.env.CODEX_HOME || join(homedir(), '.codex'), '.codex-global-state.sqlite');
    let cache: { stamp: string; projects: Map<string, CodexProject>; assignments: Map<string, string> } | undefined;
    const stamp = () => [path, path + '-wal'].map(file => {
        const stat = statSync(file, { throwIfNoEntry: false, bigint: true });
        return stat && [stat.ino, stat.size, stat.mtimeNs, stat.ctimeNs].join(':');
    }).join('|');
    const snapshot = () => {
        let db: DatabaseSync | undefined;
        try {
            const before = stamp();
            if (cache?.stamp === before) return cache;
            db = new DatabaseSync(path, { readOnly: true });
            const rows = db.prepare(`SELECT key,value FROM settings WHERE scope='global' AND key IN
                ('local-projects','project-order','thread-project-assignments','projectless-thread-ids')`).all();
            const values = new Map(rows.map(row => [row.key, JSON.parse(String(row.value)) as unknown]));
            const records = object(values.get('local-projects')), order = values.get('project-order');
            const projects = new Map<string, CodexProject>();
            for (const id of new Set([...(Array.isArray(order) ? order.filter(id => typeof id === 'string') : []), ...Object.keys(records)])) {
                if (!id || !Object.hasOwn(records, id)) continue;
                const project = object(records[id]);
                if (project.id !== undefined && project.id !== id || typeof project.name !== 'string' || !project.name.trim()) continue;
                // A multi-root workspace cannot authorize sharing with just its first folder.
                const roots = new Set(Array.isArray(project.rootPaths) ? project.rootPaths.flatMap(path =>
                    typeof path === 'string' && isAbsolute(path) ? [resolve(path)] : []) : []);
                const root = roots.size === 1 ? [...roots][0] : undefined;
                projects.set(id, { id, name: project.name.trim(), root: root ?? '' });
            }
            const assignments = new Map<string, string>();
            for (const [session, entry] of Object.entries(object(values.get('thread-project-assignments')))) {
                const link = object(entry);
                if (link.projectKind === 'local' && typeof link.projectId === 'string' && projects.has(link.projectId))
                    assignments.set(session, link.projectId);
            }
            const outside = values.get('projectless-thread-ids');
            if (Array.isArray(outside)) for (const id of outside) assignments.delete(id);
            const current = { stamp: before, projects, assignments };
            if (stamp() !== before) { cache = undefined; return; }
            return cache = current;
        } catch { cache = undefined; }
        finally { db?.close(); }
    };
    return {
        available: () => !!snapshot(),
        list: () => [...(snapshot()?.projects.values() ?? [])],
        project: (id: string) => snapshot()?.projects.get(id),
        session: (id: string) => {
            const state = snapshot();
            return state?.projects.get(state.assignments.get(id) ?? '');
        },
    };
}
