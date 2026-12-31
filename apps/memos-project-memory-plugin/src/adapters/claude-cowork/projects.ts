import { lstat, readFile, readdir, realpath, stat } from 'node:fs/promises';
import { homedir } from 'node:os';
import { basename, isAbsolute, join, relative, resolve, sep } from 'node:path';
import type { Project } from '../projects.ts';
import { object, textField } from '../_shared/transcript.ts';

async function entries(path: string) {
  try { return await readdir(path, { withFileTypes: true }); }
  catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return [];
    throw error;
  }
}

export async function json(path: string) {
  try {
    if (!(await lstat(path)).isFile()) return;
    return object(JSON.parse(await readFile(path, 'utf8')));
  } catch (error) {
    // Desktop updates session files asynchronously. Never infer identity from a partial write.
    if (error instanceof SyntaxError || (error as NodeJS.ErrnoException).code === 'ENOENT') return;
    throw error;
  }
}

function locations(home: string) {
  return ['Claude', 'Claude-3p'].map(app => ({
    app, base: join(home, 'Library/Application Support', app, 'local-agent-mode-sessions'),
  }));
}

export async function* accounts(home = homedir()) {
  for (const {base, app} of locations(home)) {
    for (const user of await entries(base)) {
      if (!user.isDirectory()) continue;
      for (const org of await entries(join(base, user.name))) {
        if (!org.isDirectory()) continue;
        yield {dir: join(base, user.name, org.name), key: [app, user.name, org.name]};
      }
    }
  }
}

async function catalog(dir: string, onlyId?: string) {
  const data = await json(join(dir, 'spaces.json'));
  const projects = new Map<string, Project | undefined>();
  if (!Array.isArray(data?.spaces)) return projects;
  for (const item of data.spaces) {
    const space = object(item), id = textField(space, 'id');
    if (!id || (onlyId !== undefined && id !== onlyId)) continue;
    // A duplicated id cannot establish ownership, even if its folders agree.
    if (projects.has(id)) { projects.set(id, undefined); continue; }
    const folders = Array.isArray(space.folders) ? space.folders : [];
    const roots = new Set(folders.map(folder => {
      const path = textField(object(folder), 'path');
      return path && isAbsolute(path) ? resolve(path) : '';
    }));
    const root = roots.size === 1 ? [...roots][0]! : '';
    const project: Project = {name: textField(space, 'name')?.trim() || basename(root) || id, root};
    if (!root) project.bindingUnavailable = roots.size > 1 ? 'multiple-directories' : 'no-directory';
    else if (!await stat(root).then(info => info.isDirectory(), () => false)) project.bindingUnavailable = 'directory-unavailable';
    projects.set(id, project);
  }
  return projects;
}

export async function projects(home?: string) {
  const found: Project[] = [];
  for await (const {dir, key} of accounts(home)) {
    for (const [id, project] of await catalog(dir)) {
      if (project) found.push({...project, workspaceKey: JSON.stringify([...key, id])});
    }
  }
  return found;
}

export type Session = {
  nativeSessionId: string;
  cliSessionId: string;
  cwd: string;
  path: string;
};

// Only the Desktop session can assign a project. Its sandbox cwd is unrelated.
async function readSession(dir: string, id: string, projects?: Map<string, Project | undefined>): Promise<Session | undefined> {
  const match = /^local_([a-f0-9]{8})-[a-f0-9-]+$/i.exec(id);
  if (!match) return;
  const meta = await json(join(dir, id + '.json'));
  if (!meta || meta.sessionId !== id || typeof meta.spaceId !== 'string') return;
  const project = (projects ?? await catalog(dir, meta.spaceId)).get(meta.spaceId);
  const cliSessionId = textField(meta, 'cliSessionId');
  if (!project?.root || project.bindingUnavailable || !cliSessionId || !/^[a-f0-9-]+$/i.test(cliSessionId)) return;
  const cwd = project.root;
  const selected = meta.userSelectedFolders;
  if (Array.isArray(selected) && selected.length && !selected.some(path =>
    typeof path === 'string' && isAbsolute(path) && resolve(path) === cwd)) return;
  const path = join(dir, match[1]!, '.claude/projects/session', cliSessionId + '.jsonl');
  return {nativeSessionId: id, cliSessionId, cwd, path};
}

export async function* sessions(home?: string, nativeSessionId?: string): AsyncGenerator<Session> {
  for await (const account of accounts(home)) {
    const dir = await realpath(account.dir);
    if (nativeSessionId) {
      const session = await readSession(dir, nativeSessionId);
      if (session) yield session;
      continue;
    }
    const projects = await catalog(dir);
    if (!projects.size) continue;
    for (const entry of await entries(dir)) {
      if (!entry.isFile() || !entry.name.endsWith('.json')) continue;
      const session = await readSession(dir, basename(entry.name, '.json'), projects);
      if (session) yield session;
    }
  }
}

export type Source = Pick<Session, 'nativeSessionId' | 'cwd' | 'path'>;

export async function currentSession(source: Source, home = homedir()) {
  // A saved path identifies the account. Re-read its session and project before replay.
  for (const {base} of locations(await realpath(home))) {
    const [user, org] = relative(base, source.path).split(sep);
    if (!user || user === '..' || !org) continue;
    const dir = join(base, user, org);
    if (await realpath(dir).catch(() => undefined) !== dir) return;
    const session = await readSession(dir, source.nativeSessionId);
    if (session?.path === source.path && session.cwd === source.cwd) return session;
  }
}

export async function hookSession(input: Record<string, unknown>, home?: string) {
  const id = textField(input, 'session_id');
  if (!id) return;
  const path = textField(input, 'transcript_path');
  let found: Session | undefined;
  for await (const session of sessions(home, id.startsWith('local_') ? id : undefined)) {
    if (session.cliSessionId !== id && session.nativeSessionId !== id) continue;
    if (found) return;
    found = session;
  }
  if (!found) return;
  if (path && resolve(path) !== found.path && await realpath(path).catch(() => undefined) !== found.path) return;
  return found;
}

export async function safeTranscript(session: Session) {
  const path = session.path;
  try {
    // The transcript must stay inside the session, even if a child was replaced by a link.
    return await realpath(path) === path && (await lstat(path)).isFile();
  } catch { return false; }
}
