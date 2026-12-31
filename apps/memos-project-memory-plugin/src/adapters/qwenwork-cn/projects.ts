import { homedir } from 'node:os';
import { isAbsolute, join, resolve } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import type { Project } from '../projects.ts';

export function qwenWorkProjects(home = homedir()): Project[] | undefined {
  let db: DatabaseSync | undefined;
  try {
    db = new DatabaseSync(join(home, 'Library/Application Support/QwenWorkCN/data/agents.db'), { readOnly: true });
    // A project can have several roots. Its chats never supply the project name.
    const projects = new Map<string, Project>();
    const rows = db.prepare(`
      SELECT j.value AS path, p.name FROM local_projects p, json_each(p.root_paths) j
        WHERE p.deleted_at IS NULL AND json_valid(p.root_paths) AND j.type='text'
      UNION ALL
      SELECT worktree_path, CASE WHEN count(*)=1 AND worktree_path LIKE '%/task-workspaces/%' THEN max(name) END
        FROM chats
        WHERE local_project_id IS NULL AND chat_type='task' AND deleted_at IS NULL AND archived_at IS NULL
        GROUP BY worktree_path`).all();
    for (const { path, name } of rows) {
      if (typeof path !== 'string' || !isAbsolute(path)) continue;
      const root = resolve(path);
      if (!projects.has(root)) projects.set(root, { root, name: typeof name === 'string' ? name.trim() : '' });
    }
    return [...projects.values()];
  } catch { /* Older installations only expose transcript directories. */ }
  finally { db?.close(); }
}
