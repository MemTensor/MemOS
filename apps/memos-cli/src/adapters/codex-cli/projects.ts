import { readdirSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { isAbsolute, join, resolve } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { object } from '../_shared/transcript.ts';

export type CodexProject = { id: string; name: string; root: string; cli?: boolean };
const prefix = 'codex-project:';
export const codexProjectKey = (id: string) => id.startsWith('codex-cli-project:') ? id : prefix + id;
export const isCodexProjectKey = (id: string) => id.startsWith(prefix) || id.startsWith('codex-cli-project:');

export function codexProjects(home?: string) {
    const directory = home ? join(home, '.codex') : process.env.CODEX_HOME || join(homedir(), '.codex');
    const path = join(directory, '.codex-global-state.sqlite');
    // An unassigned Desktop chat is not evidence of a CLI session. Only the
    // host's local thread index may supply this fallback, never a tool argument.
    let index: string | undefined;
    function cliDirectory(id: string) {
        let db: DatabaseSync | undefined;
        try {
            index ??= readdirSync(directory).filter(name => /^state_\d+\.sqlite$/.test(name))
                .sort((a,b) => b.localeCompare(a, 'en', { numeric:true }))[0];
            if (!index) return;
            db = new DatabaseSync(join(directory,index), { readOnly:true });
            const row = db.prepare("SELECT cwd FROM threads WHERE id=? AND source='cli'").get(id);
            if (typeof row?.cwd === 'string' && isAbsolute(row.cwd)) return resolve(row.cwd);
        } catch { index = undefined; }
        finally { db?.close(); }
    }
    let cache: { stamp: string; projects: Map<string, CodexProject>; multiRoots: Map<string, string[]>; assignments: Map<string, string>; excluded: Set<string>; projectless: Set<string> } | undefined;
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
            const local = values.get('local-projects'), order = values.get('project-order');
            if (!local || typeof local !== 'object' || Array.isArray(local)) return;
            const records = local as Record<string, unknown>, ids = Object.keys(records);
            const projects = new Map<string, CodexProject>();
            const multiRoots = new Map<string, string[]>();
            for (const id of new Set([...(Array.isArray(order) ? order.filter(id => typeof id === 'string') : []), ...ids])) {
                if (!id || !Object.hasOwn(records, id)) continue;
                const project = object(records[id]);
                if (project.id !== undefined && project.id !== id || typeof project.name !== 'string' || !project.name.trim()) continue;
                const first = Array.isArray(project.rootPaths) ? project.rootPaths[0] : undefined;
                const root = typeof first === 'string' && isAbsolute(first) ? resolve(first) : '';
                // Only a complete ordered list can prove a primary change. Never expose
                // additional roots as separate projects or as implicit CLI grants.
                if (!id.startsWith('codex-cli-project:') && Array.isArray(project.rootPaths) && project.rootPaths.length > 1
                    && project.rootPaths.every(path => typeof path === 'string' && isAbsolute(path)))
                    multiRoots.set(codexProjectKey(id),project.rootPaths.map(path => resolve(path)));
                projects.set(id, { id, name: project.name.trim(), root });
            }
            if (ids.length && !projects.size) return;
            const assignments = new Map<string, string>();
            for (const [session, entry] of Object.entries(object(values.get('thread-project-assignments')))) {
                const link = object(entry);
                if (link.projectKind === 'local' && typeof link.projectId === 'string' && projects.get(link.projectId)?.root)
                    assignments.set(session, link.projectId);
            }
            const outside = values.get('projectless-thread-ids');
            if (Array.isArray(outside)) for (const id of outside) assignments.delete(id);
            const excluded = new Set(Object.keys(object(values.get('thread-project-assignments'))));
            if (Array.isArray(outside)) for (const id of outside) excluded.add(id);
            if (stamp() !== before) return;
            return cache = { stamp: before, projects, multiRoots, assignments, excluded, projectless:new Set(Array.isArray(outside) ? outside : []) };
        } catch { return; }
        finally { db?.close(); }
    };
    return {
        available: () => !!snapshot(),
        missingReason: (id: string) => {
            const state = snapshot();
            if (!state) return 'codex_index_unavailable';
            if (state.projectless.has(id)) return 'codex_projectless';
            if (state.excluded.has(id)) return 'codex_assignment_invalid';
            return cliDirectory(id) ? 'codex_cli_unbound' : 'codex_source_unverified';
        },
        list: () => {
            const state = snapshot();
            return state && [...state.projects.values()];
        },
        multiRoots: () => snapshot()?.multiRoots,
        project: (id: string) => snapshot()?.projects.get(id),
        cliRoot: (id: string) => {
            const state = snapshot();
            return state?.excluded.has(id) ? undefined : cliDirectory(id);
        },
        session: (id: string) => {
            const state = snapshot();
            return state?.projects.get(state.assignments.get(id) ?? '');
        },
    };
}
