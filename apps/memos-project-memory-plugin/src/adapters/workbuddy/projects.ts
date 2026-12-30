import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { isAbsolute, join, resolve } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import type { CodexProject } from '../codex-cli/projects.ts';
import { object } from '../_shared/transcript.ts';
import { workbuddyConfigDir } from './paths.ts';

export const workbuddyScopePrefix = 'workbuddy-scope:';
const identifier = /^[A-Za-z0-9_-]+$/;
const rootPath = (path: unknown) => typeof path === 'string' && isAbsolute(path) ? resolve(path) : '';

export function workbuddyProjects(home?: string) {
    const root = () => workbuddyConfigDir(home);
    const database = () => join(root(), 'workbuddy.db');
    const cache = new Map<string, { revision: string; names: Map<string, string> }>();

    function names(file: string) {
        const stat = statSync(file);
        const revision = [stat.ino, stat.size, stat.mtimeMs, stat.ctimeMs].join(':');
        const previous = cache.get(file);
        if (previous?.revision === revision) return { names: previous.names, updatedAt: stat.mtimeMs };
        const catalog = object(JSON.parse(readFileSync(file, 'utf8')))['projectlist:v1'];
        const names = new Map<string, string>();
        for (const value of Array.isArray(catalog) ? catalog : []) {
            const { projectId, name } = object(value);
            if (typeof projectId === 'string' && identifier.test(projectId) && typeof name === 'string' && name.trim())
                names.set(projectId, name.trim());
        }
        cache.set(file, { revision, names });
        return { names, updatedAt: stat.mtimeMs };
    }

    function projectNames(userId: unknown) {
        const found = new Map<string, { name: string; updatedAt: number }>();
        if (typeof userId !== 'string' || !identifier.test(userId)) return found;
        const storage = join(root(), 'storage'), owner = 'user-' + userId;
        try {
            for (const entry of readdirSync(storage, { withFileTypes: true })) {
                if (!entry.isDirectory() || entry.name !== owner && !entry.name.startsWith(owner + '-')) continue;
                const scoped = join(storage, entry.name, 'scoped');
                let directories;
                try { directories = readdirSync(scoped, { withFileTypes: true }); } catch { continue; }
                for (const directory of directories) {
                    if (!directory.isDirectory()) continue;
                    try {
                        const catalog = names(join(scoped, directory.name, 'conversation-list.json'));
                        for (const [id, name] of catalog.names)
                            if ((found.get(id)?.updatedAt ?? -1) < catalog.updatedAt)
                                found.set(id, { name, updatedAt: catalog.updatedAt });
                    } catch { /* An unfinished or unavailable desktop cache has no verified names. */ }
                }
            }
        } catch { /* The project list is optional until WorkBuddy loads it. */ }
        return found;
    }

    function group(id: unknown, name: unknown, path: unknown): CodexProject | null {
        return typeof id === 'string' && identifier.test(id) && typeof name === 'string' && name.trim()
            ? { id: 'group:' + id, name: name.trim(), root: rootPath(path) } : null;
    }

    // undefined is a directory session. null is an unresolved or nonlocal session.
    function session(id: string): CodexProject | null | undefined {
        let db: DatabaseSync | undefined;
        try {
            const path = database();
            try { statSync(path); }
            catch (error) { return (error as NodeJS.ErrnoException).code === 'ENOENT' ? undefined : null; }
            db = new DatabaseSync(path, { readOnly: true });
            const columns = new Set(db.prepare('PRAGMA table_info(sessions)').all().map(row => row.name));
            const affiliation = ['user_id', 'project_id', 'space_id'].map(name => columns.has(name) ? name : 'NULL AS ' + name);
            const row = db.prepare(`SELECT transport,${affiliation.join(',')} FROM sessions
                WHERE id=? AND (deleted_at IS NULL OR deleted_at<0)`).get(id);
            if (!row || row.transport !== 'local') return null;
            if (typeof row.project_id === 'string' && row.project_id) {
                const project = projectNames(row.user_id).get(row.project_id);
                return project ? { id: 'project:' + row.project_id, name: project.name, root: '' } : null;
            }
            if (!row.space_id || row.space_id === '-1') return;
            const found = db.prepare(`SELECT id,name,source_kind,COALESCE(NULLIF(primary_folder_path,''),create_folder_path) AS root
                FROM spaces WHERE id=? AND user_id=? AND status='active' AND deleted_at=-1 AND transport='local'`)
                .get(row.space_id, row.user_id);
            if (!found) return null;
            if (found.source_kind === 'seed') return;
            return group(found.id, found.name, found.root);
        } catch { return null; }
        finally { db?.close(); }
    }

    function list(): CodexProject[] {
        let db: DatabaseSync | undefined;
        try {
            db = new DatabaseSync(database(), { readOnly: true });
            const groups = db.prepare(`SELECT id,name,COALESCE(NULLIF(primary_folder_path,''),create_folder_path) AS root FROM spaces
                WHERE source_kind='user' AND status='active' AND deleted_at=-1 AND transport='local' ORDER BY rowid`).all()
                .flatMap(row => group(row.id, row.name, row.root) ?? []);
            const accountIds = db.prepare('SELECT user_id FROM sessions UNION SELECT user_id FROM spaces').all();
            const projects = new Map<string, CodexProject>();
            for (const account of accountIds) {
                for (const [id, entry] of projectNames(account.user_id)) {
                    const key = 'project:' + id;
                    projects.set(key, { id: key, name: entry.name, root: '' });
                }
            }
            return [...projects.values(), ...groups];
        } catch { return []; }
        finally { db?.close(); }
    }

    function available() {
        try { return existsSync(database()); } catch { return false; }
    }
    return { session, list, project: (id: string) => list().find(project => project.id === id), available };
}
