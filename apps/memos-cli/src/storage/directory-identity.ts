import { statSync } from 'node:fs';
import { isAbsolute, resolve } from 'node:path';
import type { DatabaseSync } from 'node:sqlite';

type Identity = { directoryKey: string | null; birthtimeNs: string | null };
type Directory = Identity & { id: string; root: string };
export type DirectoryIssue = 'directory-changed' | 'directory-unavailable' | 'directory-conflict';

export class DirectoryConflict extends Error {
    issue: DirectoryIssue;
    constructor(issue: DirectoryIssue) {
        super({
            'directory-changed': '工作目录已被替换，请核对项目和 Space 绑定',
            'directory-unavailable': '无法访问原工作目录，请检查目录位置及访问权限',
            'directory-conflict': '目录匹配到多个项目，请明确选择项目',
        }[issue]);
        this.issue = issue;
    }
}

// No path scans. Only a missing old name can prove a move; access errors cannot.
function inspect(root: string) {
    if (!isAbsolute(root)) return;
    try {
        const stat = statSync(root, { bigint: true, throwIfNoEntry: false });
        if (!stat) return;
        if (!stat.isDirectory()) return null;
        return {
            directoryKey: stat.ino > 0n ? String(stat.dev) + ':' + stat.ino : null,
            birthtimeNs: stat.birthtimeNs > 0n ? String(stat.birthtimeNs) : null,
        };
    } catch { return null; }
}

export function directoryMissing(root: string) {
    return isAbsolute(root) && inspect(root) === undefined;
}

export function directoryIdentity(root: string): Identity {
    return inspect(root) ?? { directoryKey: null, birthtimeNs: null };
}

export function sameDirectory(stored: Identity, observed: Identity) {
    return !!stored.directoryKey && stored.directoryKey === observed.directoryKey
        && (!stored.birthtimeNs || stored.birthtimeNs === observed.birthtimeNs);
}

export function directoryIssue(project: Identity & { root:string }): DirectoryIssue | undefined {
    if (project.directoryKey === null) return;
    const current = inspect(project.root);
    if (!current) return 'directory-unavailable';
    if (!sameDirectory(project,current)) return 'directory-changed';
}

export function migrateDirectories(db: DatabaseSync) {
    const columns = db.prepare('PRAGMA table_info(projects)').all();
    db.exec('SAVEPOINT directory_identity');
    try {
        if (!columns.some(c => c.name === 'directoryKey')) db.exec('ALTER TABLE projects ADD COLUMN directoryKey TEXT');
        if (!columns.some(c => c.name === 'birthtimeNs')) db.exec('ALTER TABLE projects ADD COLUMN birthtimeNs TEXT');
        db.exec('CREATE INDEX IF NOT EXISTS project_directory_key ON projects(directoryKey); CREATE INDEX IF NOT EXISTS project_root ON projects(root)');
        if (!columns.some(c => c.name === 'directoryKey')) {
            const save = db.prepare('UPDATE projects SET directoryKey=?,birthtimeNs=? WHERE id=?');
            for (const row of db.prepare('SELECT id,root FROM projects').all()) {
                const identity = inspect(String(row.root));
                // An empty key marks an unverified legacy path. Never attach its grants
                // to a new directory that happens to appear there after the upgrade.
                if (!identity) save.run('',null,row.id);
                else save.run(identity.directoryKey,identity.birthtimeNs,row.id);
            }
        }
        db.exec('RELEASE directory_identity');
    } catch (e) { db.exec('ROLLBACK TO directory_identity; RELEASE directory_identity'); throw e; }
}

/** A caller supplies a native project id only when the host has proved membership. */
export function matchDirectory(db: DatabaseSync, root: string, writable: boolean, projectId?: string) {
    root = resolve(root);
    const identity = inspect(root);
    const rows = (projectId
        ? db.prepare('SELECT * FROM projects WHERE id=?').all(projectId)
        : db.prepare(`SELECT * FROM projects WHERE id NOT LIKE 'antigravity-project:%' AND id NOT LIKE 'codex-project:%' AND id NOT LIKE 'codex-cli-project:%'
              AND (root=? OR directoryKey=?)`).all(root,identity?.directoryKey ?? null)) as unknown as (Directory & {name:string;createdAt:string})[];
    if (rows.length > 1) throw new DirectoryConflict('directory-conflict');
    const row = rows[0];
    if (!row) return;
    if (row.directoryKey === null) {
        if (row.root !== root) return;
        if (identity?.directoryKey && writable)
            db.prepare('UPDATE projects SET directoryKey=?,birthtimeNs=? WHERE id=? AND directoryKey IS NULL').run(identity.directoryKey,identity.birthtimeNs,row.id);
        return row;
    }
    if (!identity) throw new DirectoryConflict('directory-unavailable');
    if (!sameDirectory(row,identity)) throw new DirectoryConflict('directory-changed');
    if (row.root === root) return row;
    const old = inspect(row.root);
    if (old && sameDirectory(row,old)) return row; // Alias, keep the canonical spelling.
    if (old !== undefined) throw new DirectoryConflict('directory-conflict');
    if (!writable) return row;
    // An observed rename does not grant consent or create an upload window.
    db.exec('SAVEPOINT move_directory');
    try {
        const changed = db.prepare('UPDATE projects SET root=? WHERE id=? AND root=? AND directoryKey=?')
            .run(root,row.id,row.root,row.directoryKey);
        if (!changed.changes) throw new DirectoryConflict('directory-conflict');
        for (const table of ['create_hosts','create_contexts']) {
            db.prepare(`UPDATE ${table} SET cwd=? WHERE cwd=? AND (
                (agentType,nativeSessionId) IN (SELECT s.agentType,s.nativeSessionId FROM sessions s
                    JOIN project_agents a ON a.id=s.objectId WHERE a.projectId=?)
                OR (agentType<>'codex-cli' AND agentType IN (SELECT agentType FROM project_agents WHERE projectId=?)
                    AND NOT EXISTS(SELECT 1 FROM sessions s WHERE s.agentType=${table}.agentType AND s.nativeSessionId=${table}.nativeSessionId))
            )${table === 'create_contexts' ? ' AND current=1 AND endedAt IS NULL' : ''}`).run(root,row.root,row.id,row.id);
        }
        db.exec('RELEASE move_directory');
    } catch (error) { db.exec('ROLLBACK TO move_directory; RELEASE move_directory'); throw error; }
    return { ...row, root };
}
