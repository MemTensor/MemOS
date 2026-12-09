import { createHash } from 'node:crypto';
import { chmod, lstat, mkdir, mkdtemp, readFile, readlink, realpath, rename, rm, writeFile } from 'node:fs/promises';
import { basename, dirname, isAbsolute, join, resolve } from 'node:path';
import { object } from './transcript.ts';

export interface InstallPlan {
  id: string;
  path: string;
  previous: Record<string, unknown>;
  manifest: Record<string, unknown>;
  writes: Array<{ path: string; text: string }>;
  configs: Array<{ path: string; text: string; before: string | null }>;
  instructions: string[];
}
export const digest = (text: string): string => createHash('sha256').update(text).digest('hex');
export async function readText(path: string): Promise<string | null> {
  try { return await readFile(path, 'utf8'); }
  catch (error) { if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null; throw error; }
}
export function ownedFiles(manifest: Record<string, unknown>): Array<{ path: string; hash: string }> {
  const files = [...(Array.isArray(manifest.skillFiles) ? manifest.skillFiles : []), ...(Array.isArray(manifest.files) ? manifest.files : [])];
  if (typeof manifest.skillFile === 'string') files.push({ path: manifest.skillFile, hash: manifest.skillHash });
  return files.map(object).map(file => {
    if (typeof file.path !== 'string' || !isAbsolute(file.path) || typeof file.hash !== 'string') throw new Error('Invalid MemOS installation file record');
    return { path: file.path, hash: file.hash };
  });
}
export function skillRoot(manifest: Record<string, unknown>, fallback: string): string {
  const roots = new Set(ownedFiles(manifest).flatMap(file => {
    let directory = dirname(file.path);
    const name = basename(file.path);
    if (name.endsWith('.md') && basename(directory) === 'references') directory = dirname(directory);
    else if (!['SKILL.md', 'search.mjs', 'create.mjs'].includes(name)) return [];
    return basename(directory).startsWith('memos-') ? [dirname(directory)] : [];
  }));
  if (roots.size > 1) throw new Error('Ambiguous installed Skill directories; preserve the installation and repair its manifest first');
  if (!roots.size && ownedFiles(manifest).length) throw new Error('Cannot determine the previous Skill directory from its installation record');
  return roots.values().next().value ?? fallback;
}
/** Resolve existing parent links too, so aliases of a shared directory form one update group. */
export async function installPath(path: string): Promise<string> {
  if (!isAbsolute(path)) throw new Error(`Installation path must be absolute: ${path}`);
  try { return await realpath(path); }
  catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
    const stat = await lstat(path).catch(error => { if (error.code !== 'ENOENT') throw error; return null; });
    if (stat?.isSymbolicLink()) return installPath(resolve(dirname(path), await readlink(path)));
    const parent = dirname(path);
    return parent === path ? resolve(path) : join(await installPath(parent), basename(path));
  }
}
export function recordedPaths(manifest: Record<string, unknown>): string[] {
  return [...ownedFiles(manifest).map(file => file.path), ...[manifest.configPath, object(manifest.dshConfig).path].filter((path): path is string => typeof path === 'string')];
}

/** Resolve every owner before uninstall changes configuration or removes files. */
export async function unsharedFiles(manifest: Record<string, unknown>, others: Record<string, unknown>[]): Promise<Array<{ path: string; hash: string }>> {
  const shared = new Set<string>();
  for (const other of others) {
    if (other.installed === false) continue;
    for (const path of recordedPaths(other)) shared.add(await installPath(path));
  }
  const files = new Map<string, { path: string; hash: string }>();
  for (const file of ownedFiles(manifest)) {
    const path = await installPath(file.path);
    if (!shared.has(path)) files.set(path, file);
  }
  return [...files.values()];
}

/** Commit one connected group. All validation precedes writes; manifests are published last. */
export async function commitInstallPlans(plans: InstallPlan[], others: Record<string, unknown>[] = []): Promise<Set<string>> {
  const originals = new Map<string, string | null>();
  const desired = new Map<string, string | null>();
  const affected = new Map<string, Set<string>>();
  const old = new Map<string, Set<string>>();
  const external = new Set<string>();
  for (const manifest of others) if (manifest.installed !== false) for (const path of recordedPaths(manifest)) external.add(await installPath(path));
  for (const plan of plans) for (const file of ownedFiles(plan.previous)) {
    const path = await installPath(file.path);
    if (!old.has(path)) old.set(path, new Set());
    old.get(path)!.add(file.hash);
  }
  async function snapshot(path: string) {
    if (!originals.has(path)) originals.set(path, await readText(path));
    return originals.get(path)!;
  }
  async function stage(file: { path: string; text: string }, plan: InstallPlan, config = false) {
    const path = await installPath(file.path), current = await snapshot(path);
    if (desired.has(path) && desired.get(path) !== file.text) throw new Error(`Conflicting adapter contents for shared file: ${path}`);
    if (!config && current !== null && current !== file.text && !old.get(path)?.has(digest(current))) throw new Error(`Existing file is not owned by MemOS (modified): ${path}`);
    if (external.has(path) && current !== file.text) throw new Error(`Shared file requires updating its other configured Agent(s) together: ${path}`);
    desired.set(path, file.text);
    if (!affected.has(path)) affected.set(path, new Set());
    affected.get(path)!.add(plan.id);
  }
  for (const plan of plans) {
    for (const file of plan.writes) await stage(file, plan);
    for (const file of plan.configs) {
      if (await snapshot(await installPath(file.path)) !== file.before) throw new Error(`Configuration changed during update: ${file.path}`);
      await stage(file, plan, true);
    }
  }
  for (const plan of plans) for (const file of ownedFiles(plan.previous)) {
    const path = await installPath(file.path);
    if (desired.has(path) || external.has(path)) continue;
    const link = await lstat(file.path).catch(error => { if (error.code !== 'ENOENT') throw error; return null; });
    if (link?.isSymbolicLink()) { plan.instructions.push(`保留旧文件链接及其目标：${file.path}`); continue; }
    const current = await snapshot(path);
    if (current !== null && digest(current) === file.hash) {
      desired.set(path, null);
      affected.set(path, new Set(plans.filter(item => ownedFiles(item.previous).some(old => old.path === file.path)).map(item => item.id)));
    } else if (current !== null) plan.instructions.push(`保留已修改的旧文件：${file.path}`);
  }
  const changed = new Set<string>();
  for (const [path, text] of desired) if (text !== originals.get(path)) for (const id of affected.get(path) ?? []) changed.add(id);
  for (const plan of plans) {
    const path = await installPath(plan.path), current = await snapshot(path);
    if (current !== null && JSON.stringify(JSON.parse(current)) !== JSON.stringify(plan.previous)) throw new Error(`Installation record changed during update: ${plan.path}`);
    // Ignore formatting and preserve timestamps on a genuinely unchanged installation.
    const same = current !== null && JSON.stringify(JSON.parse(current)) === JSON.stringify(plan.manifest);
    if (!same) changed.add(plan.id);
    if (changed.has(plan.id) && 'installedAt' in plan.manifest) plan.manifest.installedAt = new Date().toISOString();
    if (!same || changed.has(plan.id)) desired.set(path, JSON.stringify(plan.manifest, null, 2) + '\n');
  }
  const applied: string[] = [];
  async function replace(path: string, text: string | null) {
    if (text === null) { await rm(path, { force: true }); return; }
    await mkdir(dirname(path), { recursive: true });
    const staging = await mkdtemp(join(dirname(path), '.memos-install-'));
    try {
      const file = join(staging, 'content');
      await writeFile(file, text, { mode: 0o600 });
      const stat = await lstat(path).catch(error => { if (error.code !== 'ENOENT') throw error; return null; });
      if (stat) {
        if (!stat.isFile()) throw new Error(`Installation target is not a regular file: ${path}`);
        await chmod(file, stat.mode & 0o777);
      }
      await rename(file, path);
    } finally { await rm(staging, { recursive: true, force: true }); }
  }
  try {
    for (const [path, text] of desired) {
      if (text === originals.get(path)) continue;
      if (await readText(path) !== originals.get(path)) throw new Error(`File changed during update: ${path}`);
      applied.push(path);
      await replace(path, text);
    }
  } catch (error) {
    const failures: unknown[] = [error];
    for (const path of applied.reverse()) try {
      const current = await readText(path);
      if (current === originals.get(path)) continue;
      if (current !== desired.get(path)) throw new Error(`Cannot roll back a concurrently modified file: ${path}`);
      await replace(path, originals.get(path)!);
    } catch (rollbackError) { failures.push(rollbackError); }
    if (failures.length > 1) throw new AggregateError(failures, failures.map(error => String(error)).join('\n'));
    throw error;
  }
  return changed;
}
