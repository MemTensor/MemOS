import { readFileSync } from 'node:fs';
import { readFile, readdir, stat } from 'node:fs/promises';
import { homedir } from 'node:os';
import { basename, dirname, isAbsolute, join, resolve } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { object } from '../_shared/transcript.ts';
import type { Project } from '../projects.ts';

const sidebarKey = 'cursor/glass.additionalProjects';
const removedKey = 'cursor/glass.removedProjects';

function localWorkspacePath(input: unknown): string | undefined {
    const uri = object(input);
    return uri.scheme === 'file' && typeof uri.fsPath === 'string' && isAbsolute(uri.fsPath) ? resolve(uri.fsPath) : undefined;
}

function workspaceFolders(config: string): string[] | undefined {
    try {
        const workspace = object(JSON.parse(readFileSync(config, 'utf8')));
        if (!Array.isArray(workspace.folders)) return;
        const roots = workspace.folders.map(value => {
            const folder = object(value);
            return typeof folder.path === 'string' && folder.path.trim() ? resolve(dirname(config), folder.path) : undefined;
        });
        if (roots.length && roots.every((root): root is string => !!root)) return [...new Set(roots)];
    } catch { /* The workspace file is unavailable or has an unfamiliar format. */ }
}

/** Projects pinned in Grok Build's desktop sidebar, in host order. */
export function grokDesktopProjects(home = homedir()): Project[] | undefined {
    const dbPath = join(home, 'Library/Application Support/Cursor/User/globalStorage/state.vscdb');
    let db: DatabaseSync | undefined;
    try {
        db = new DatabaseSync(dbPath, { readOnly: true });
        const rows = db.prepare('SELECT key,value FROM ItemTable WHERE key IN (?,?)').all(sidebarKey, removedKey);
        const sidebar = JSON.parse(String(rows.find(row => row.key === sidebarKey)?.value ?? 'null'));
        const removed = JSON.parse(String(rows.find(row => row.key === removedKey)?.value ?? '[]'));
        if (!Array.isArray(sidebar) || !Array.isArray(removed)) return;
        const excluded = new Set(removed.map(row => object(row).id));
        const projects: Project[] = [], seen = new Set<string>(), owners = new Map<string, number>();
        for (const item of sidebar) {
            const entry = object(item), workspace = object(entry.workspaceIdentifier);
            if (entry.type !== 'workspace' || typeof entry.id !== 'string' || seen.has(entry.id) || excluded.has(entry.id)
                || typeof entry.name !== 'string' || !entry.name.trim() || entry.remoteAuthority) continue;
            const config = localWorkspacePath(workspace.configPath);
            const directory = localWorkspacePath(workspace.uri);
            const roots = directory ? [directory] : config ? workspaceFolders(config) ?? [] : [];
            const folder = roots.length === 1 ? roots[0] : undefined;
            if (!folder && !config) continue;
            seen.add(entry.id);
            for (const root of roots) owners.set(root, (owners.get(root) ?? 0) + 1);
            projects.push({ name: entry.name.trim(), root: folder ?? config!, workspaceKey: entry.id,
                ...(folder ? {} : { workspaceFile: true }) });
        }
        return projects.map(project => !project.workspaceFile && (owners.get(project.root) ?? 0) > 1
            ? { ...project, bindingUnavailable: 'shared-directory' } : project);
    } catch { /* The desktop catalog is unavailable. */ }
    finally { db?.close(); }
}

/** Directory-only Grok installs record workspace paths on each session, even before MemOS capture. */
export async function grokSessionDirectories(options: { home?: string } = {}): Promise<Project[]> {
    const grok = options.home ? join(options.home, '.grok') : process.env.GROK_HOME || join(homedir(), '.grok');
    const paths = new Set<string>();
    for (const host of ['agent-host-daemon', 'agent-host']) {
        const sessions = join(grok, host, 'sessions');
        for (const entry of await readdir(sessions, { withFileTypes: true }).catch(() => [])) {
            if (!entry.isDirectory()) continue;
            try {
                const meta = object(JSON.parse(await readFile(join(sessions, entry.name, 'meta.json'), 'utf8')));
                if (meta.sessionId !== entry.name || meta.isArchived === true || !Array.isArray(meta.workspacePaths)) continue;
                for (const root of meta.workspacePaths)
                    if (typeof root === 'string' && isAbsolute(root)) paths.add(resolve(root));
            } catch { /* Concurrent or incomplete metadata is ignored. */ }
        }
    }
    const local: Project[] = [];
    for (const root of paths) if ((await stat(root).catch(() => undefined))?.isDirectory()) local.push({ name: basename(root) || root, root });
    return local.sort((left, right) => left.root.localeCompare(right.root));
}
