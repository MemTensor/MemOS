import { homedir } from 'node:os';
import { join, isAbsolute, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { object } from '../_shared/transcript.ts';

export const appId = 'antigravity-app';
export const appPrefix = 'antigravity-project:';
const uuid = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i;

export function antigravityProjects(home = homedir()) {
    const directory = join(home,'.gemini/config/projects');
    const database = join(home,'.gemini/antigravity/conversation_summaries.db');
    type Project = { id: string; name: string; root: string };
    function project(id: string): Project | undefined {
        if (!uuid.test(id)) return;
        try {
            const raw = object(JSON.parse(readFileSync(join(directory,id+'.json'),'utf8')));
            // The CLI, workspace-only entries and ungrouped chats share this catalog.
            if (raw.id !== id || raw.isWorkspaceOnly !== false || raw.isArchived || raw.deletedAt
                || typeof raw.name !== 'string' || !raw.name.trim()) return;
            const resources = object(raw.projectResources).resources;
            const roots = new Set<string>();
            for (const resource of Array.isArray(resources) ? resources : []) {
                const uri = object(resource).folderUri;
                if (typeof uri !== 'string' || !uri.startsWith('file:///')) continue;
                const path = fileURLToPath(uri);
                if (isAbsolute(path)) roots.add(resolve(path));
            }
            return {id,name:raw.name.trim(),root:roots.size===1 ? [...roots][0]! : ''};
        } catch { return; }
    }
    const list = () => {
        try {
            return readdirSync(directory).filter(file=>file.endsWith('.json')).sort()
                .flatMap(file => project(file.slice(0,-5)) ?? []);
        } catch { return []; }
    };
    // App and CLI can use the same folder. Only the desktop summary index
    // establishes membership. Neither a working directory nor a title is evidence.
    function lookup(id: string) {
        if (!uuid.test(id)) return;
        let db: DatabaseSync | undefined;
        try {
            db = new DatabaseSync(database,{readOnly:true});
            const row = db.prepare('SELECT project_id FROM conversation_summaries WHERE conversation_id=?').get(id);
            if (!row) return;
            return {id,project:project(String(row.project_id))};
        } catch { return; }
        finally { db?.close(); }
    }
    return {
        list, project, lookup, session: (id:string) => lookup(id)?.project,
        available: () => {
            try { return !!statSync(database,{throwIfNoEntry:false})?.isFile(); }
            catch { return false; }
        },
    };
}
