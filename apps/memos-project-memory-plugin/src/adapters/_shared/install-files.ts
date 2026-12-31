import { createHash } from 'node:crypto';
import { chmod, cp, lstat, mkdir, mkdtemp, readFile, readdir, readlink, realpath, rename, rm, writeFile } from 'node:fs/promises';
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from 'node:path';
import { object } from './transcript.ts';

export interface InstallPlan {
  id: string;
  path: string;
  previous: Record<string, unknown>;
  manifest: Record<string, unknown> | null;
  writes: Array<{ path: string; text: string }>;
  configs: Array<{ path: string; text: string; before: string | null }>;
  instructions: string[];
  skillRoots?: string[];
}
export const digest = (text: string | Uint8Array): string => createHash('sha256').update(text).digest('hex');
function customizedSkillName(version: unknown, names: Set<string>): string {
  const label = typeof version === 'string' && /^[a-z0-9][a-z0-9.+_-]{0,99}$/i.test(version) ? version : 'unknown';
  const stem = `SKILL-${label}-customized`;
  let name = stem + '.md', index = 0;
  while (names.has(name)) name = `${stem}-${++index}.md`;
  return name;
}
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
  return [...ownedFiles(manifest).map(file => file.path), ...[manifest.configPath, object(manifest.dshConfig).path, object(manifest.codexConfig).path, object(manifest.mcpConfig).path, object(manifest.workbuddyPlugin).path].filter((path): path is string => typeof path === 'string')];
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
  const skills = await prepareSkillTrees(plans, others);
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
  // Only the App/CLI pair can compose shared Antigravity settings. Retain
  // ownership checks for the rest of the file (including other plugins).
  function mergeAntigravitySettings(plan: InstallPlan, path: string, current: string | null, text: string) {
    if (plan.id!=='antigravity-app' && plan.id!=='antigravity-cli') return;
    const app = plan.id==='antigravity-app', hooks = basename(path)==='hooks.json';
    if (!hooks && basename(path)!=='mcp_config.json') return;
    const key = hooks ? (app?'memos-project-memory-app':'memos-project-memory') : (app?'memos-app':'memos');
    function parse(body: string|null) {
      const config = object(JSON.parse(body?.trim() || '{}'));
      const group = hooks ? config : object(config.mcpServers ??= {});
      return {config,group};
    }
    const original = parse(current), proposed = parse(text), combined = parse(desired.get(path) ?? current);
    const next = proposed.group[key];
    delete original.group[key]; delete proposed.group[key];
    if (JSON.stringify(original.config)!==JSON.stringify(proposed.config)) throw new Error('Unexpected changes outside '+key);
    if (next===undefined) delete combined.group[key]; else combined.group[key]=next;
    return JSON.stringify(combined.config,null,2)+'\n';
  }
  async function stage(file: { path: string; text: string }, plan: InstallPlan, config = false) {
    const path = await installPath(file.path), current = await snapshot(path);
    const shared = config && (external.has(path) || desired.has(path))
      ? mergeAntigravitySettings(plan, path, current, file.text) : undefined;
    if (shared === undefined && desired.has(path) && desired.get(path) !== file.text) throw new Error(`Conflicting adapter contents for shared file: ${path}`);
    if (!config && current !== null && current !== file.text && !old.get(path)?.has(digest(current))) throw new Error(`Existing file is not owned by MemOS (modified): ${path}`);
    if (shared === undefined && external.has(path) && current !== file.text) throw new Error(`Shared file requires updating its other configured Agent(s) together: ${path}`);
    desired.set(path, shared ?? file.text);
    if (!affected.has(path)) affected.set(path, new Set());
    affected.get(path)!.add(plan.id);
  }
  for (const plan of plans) {
    for (const file of plan.writes) if (!await skills.owns(file.path)) await stage(file, plan);
    for (const file of plan.configs) {
      if (await snapshot(await installPath(file.path)) !== file.before) throw new Error(`Configuration changed during update: ${file.path}`);
      await stage(file, plan, true);
    }
  }
  for (const plan of plans) for (const file of ownedFiles(plan.previous)) {
    if (await skills.owns(file.path)) continue;
    const path = await installPath(file.path);
    if (desired.has(path) || external.has(path)) continue;
    const link = await lstat(file.path).catch(error => { if (error.code !== 'ENOENT') throw error; return null; });
    if (link?.isSymbolicLink()) { plan.instructions.push(`Preserved the legacy file link and its target: ${file.path}`); continue; }
    const current = await snapshot(path);
    if (current !== null && digest(current) === file.hash) {
      desired.set(path, null);
      affected.set(path, new Set(plans.filter(item => ownedFiles(item.previous).some(old => old.path === file.path)).map(item => item.id)));
    } else if (current !== null) plan.instructions.push(`Preserved the modified legacy file: ${file.path}`);
  }
  const changed = new Set<string>(skills.changed);
  for (const [path, text] of desired) if (text !== originals.get(path)) for (const id of affected.get(path) ?? []) changed.add(id);
  const republish = new Set<string>();
  for (const plan of plans) {
    const path = await installPath(plan.path), current = await snapshot(path);
    if (current !== null && JSON.stringify(JSON.parse(current)) !== JSON.stringify(plan.previous)) throw new Error(`Installation record changed during update: ${plan.path}`);
    // Uninstallation uses the same ownership, staging and rollback path; remove
    // its manifest last, after configuration and owned files are committed.
    if (plan.manifest === null) {
      if (current !== null) { changed.add(plan.id); desired.set(path, null); }
      continue;
    }
    // Ignore formatting and preserve timestamps on a genuinely unchanged installation.
    const same = current !== null && JSON.stringify(JSON.parse(current)) === JSON.stringify(plan.manifest);
    if (!same) changed.add(plan.id);
    // Republish the manifest last after a repair without resetting the capture period.
    if (same && changed.has(plan.id)) republish.add(path);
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
    await skills.apply();
    for (const [path, text] of desired) {
      if (text === originals.get(path) && !republish.has(path)) continue;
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
    try { await skills.rollback(); } catch (rollbackError) { failures.push(rollbackError); }
    if (failures.length > 1) throw new AggregateError(failures, failures.map(error => String(error)).join('\n'));
    throw error;
  }
  await skills.finish();
  return changed;
}

/** Replace managed bundles transactionally while retaining customized entry-point archives. */
async function prepareSkillTrees(plans: InstallPlan[], others: Record<string, unknown>[]) {
  type Tree = { path: string; files: Map<string,string> | null; owners: Set<string>; archives?: Map<string,Buffer>; removals?: Set<string>; original?: string | null; backup?: string; next?: string | null };
  const roots = new Map<string,Set<string>>(), trees = new Map<string,Tree>();
  const memos = (name: string) => name === 'memos' || name.startsWith('memos-');
  for (const plan of plans) {
    const directories = [...plan.skillRoots ?? [], ...plan.writes.filter(file => basename(file.path) === 'SKILL.md' && memos(basename(dirname(file.path))))
      .map(file => dirname(dirname(file.path)))];
    for (const directory of directories) {
      const root = await installPath(directory), owners = roots.get(root) ?? new Set<string>();
      owners.add(plan.id); roots.set(root, owners);
    }
  }
  async function locate(path: string) {
    for (let directory = dirname(path); dirname(directory) !== directory; directory = dirname(directory)) {
      if (!memos(basename(directory))) continue;
      const root = await installPath(dirname(directory));
      const treePath = join(root,basename(directory));
      if (roots.has(root) || trees.get(treePath)?.removals) return { path: treePath, file: relative(directory,path) };
    }
  }
  for (const [root, owners] of roots) {
    const entries = await readdir(root,{withFileTypes:true}).catch(error => { if (error.code !== 'ENOENT') throw error; return []; });
    for (const entry of entries) if (memos(entry.name) && (entry.isDirectory() || entry.isSymbolicLink())) {
      const path = join(root,entry.name); trees.set(path,{path,files:null,owners});
    }
  }
  const external = new Set(await Promise.all(others.filter(manifest => manifest.installed !== false).flatMap(ownedFiles).map(file => installPath(file.path))));
  // Uninstall only recorded, unshared directories; updates may also retire old bundles.
  for (const plan of plans) if (plan.manifest === null) for (const file of ownedFiles(plan.previous)) {
    if (basename(file.path) !== 'SKILL.md' || !memos(basename(dirname(file.path))) || external.has(await installPath(file.path))) continue;
    const path = join(await installPath(dirname(dirname(file.path))), basename(dirname(file.path)));
    const tree: Tree = trees.get(path) ?? { path, files: null, owners: new Set<string>() };
    tree.removals ??= new Set(); tree.owners.add(plan.id); trees.set(path, tree);
  }
  for (const plan of plans) for (const file of plan.writes) {
    const location = await locate(file.path); if (!location) continue;
    const tree = trees.get(location.path) ?? {path:location.path,files:null,owners:roots.get(dirname(location.path))!};
    tree.files ??= new Map();
    if (tree.files.has(location.file) && tree.files.get(location.file) !== file.text) throw new Error(`Conflicting adapter contents for shared file: ${file.path}`);
    tree.files.set(location.file,file.text); trees.set(tree.path,tree);
  }
  // Original hashes and version labels belong to the previous owners, not the incoming release.
  const known = new Map<string,{hashes:Set<string>;versions:Set<unknown>}>();
  for (const plan of plans) for (const file of ownedFiles(plan.previous)) if (basename(file.path) === 'SKILL.md') {
    const location = await locate(file.path); if (!location || location.file !== 'SKILL.md') continue;
    const entry = known.get(location.path) ?? {hashes:new Set<string>(),versions:new Set<unknown>()};
    entry.hashes.add(file.hash); entry.versions.add(plan.previous.pluginVersion); known.set(location.path,entry);
  }
  for (const tree of trees.values()) {
    const entries = await readdir(tree.path,{withFileTypes:true}).catch(error => {
      if (['ENOENT','ENOTDIR'].includes(error.code)) return []; throw error;
    });
    for (const entry of entries) if (entry.isFile() && /^SKILL-.*-customized(?:-\d+)?\.md$/.test(entry.name) && !tree.files?.has(entry.name)) {
      tree.archives ??= new Map(); tree.archives.set(entry.name,await readFile(join(tree.path,entry.name)));
      if (!tree.removals) tree.files ??= new Map();
    }
    const current = await readFile(join(tree.path,'SKILL.md')).catch(error => {
      if (['ENOENT','ENOTDIR'].includes(error.code)) return null; throw error;
    });
    const previous = known.get(tree.path), next = tree.files?.get('SKILL.md');
    if (current !== null && (previous ? !previous.hashes.has(digest(current)) : next === undefined || !current.equals(Buffer.from(next)))) {
      const version = previous?.versions.size === 1 ? previous.versions.values().next().value : undefined;
      const name = customizedSkillName(version,new Set([...entries.map(entry=>entry.name),...tree.files?.keys()??[],...tree.archives?.keys()??[]]));
      tree.archives ??= new Map(); tree.archives.set(name,current);
      if (!tree.removals) tree.files ??= new Map();
      for (const plan of plans) if (tree.owners.has(plan.id)) plan.instructions.push(`Saved customized Skill: ${join(tree.path,name)}`);
    }
  }
  for (const plan of plans) if (plan.manifest === null) for (const file of ownedFiles(plan.previous)) {
    const location = await locate(file.path), tree = location && trees.get(location.path);
    if (!location || !tree?.removals || external.has(await installPath(file.path))) continue;
    const stat = await lstat(file.path).catch(error => { if (['ENOENT','ENOTDIR'].includes(error.code)) return null; throw error; });
    if (!stat) continue;
    if (location.file === 'SKILL.md') { tree.removals.add(location.file); continue; }
    let linked = stat.isSymbolicLink();
    for (let directory = dirname(location.file); directory !== '.' && !linked; directory = dirname(directory))
      linked = (await lstat(join(tree.path,directory))).isSymbolicLink();
    if (linked) { plan.instructions.push(`Preserved the legacy file link and its target: ${file.path}`); continue; }
    const current = await readFile(file.path);
    if (digest(current) === file.hash) tree.removals.add(location.file);
    else plan.instructions.push(`Preserved the modified legacy file: ${file.path}`);
  }
  async function fingerprint(path: string): Promise<string | null> {
    const hash = createHash('sha256');
    async function visit(current: string) {
      const stat = await lstat(current);
      hash.update(JSON.stringify([relative(path,current),stat.mode]));
      if (stat.isSymbolicLink()) hash.update(await readlink(current));
      else if (stat.isDirectory()) for (const name of (await readdir(current)).sort()) await visit(join(current,name));
      else if (stat.isFile()) hash.update(await readFile(current));
    }
    try { await visit(path); return hash.digest('hex'); }
    catch (error) { if (object(error).code !== 'ENOENT') throw error; return null; }
  }
  async function matches(tree: Tree) {
    if (tree.removals) return tree.removals.size === 0 && !tree.archives?.size && !tree.files;
    if (!tree.files) return tree.original === null;
    let count = 0;
    async function visit(path: string): Promise<boolean> {
      const stat = await lstat(path).catch(error => { if (error.code !== 'ENOENT') throw error; return null; });
      if (!stat || stat.isSymbolicLink()) return false;
      const name = relative(tree.path,path);
      if (stat.isDirectory()) {
        if (name && ![...tree.files!.keys()].some(file => file.startsWith(name + sep))) return false;
        for (const child of await readdir(path)) if (!await visit(join(path,child))) return false;
        return true;
      }
      const text = tree.files!.get(name) ?? tree.archives?.get(name);
      if (!stat.isFile() || text === undefined || !(await readFile(path)).equals(Buffer.from(text))) return false;
      count++; return true;
    }
    return await visit(tree.path) && count === tree.files.size + (tree.archives?.size ?? 0);
  }
  const changed = new Set<string>(), replacements: Tree[] = [];
  for (const tree of trees.values()) {
    tree.original = await fingerprint(tree.path);
    if (!await matches(tree)) { replacements.push(tree); for (const owner of tree.owners) changed.add(owner); }
  }
  for (const manifest of others) if (manifest.installed !== false) for (const file of ownedFiles(manifest)) {
    const location = await locate(file.path), tree = location && replacements.find(tree => tree.path === location.path);
    if (tree) {
      const next = tree.files?.get(location!.file) ?? tree.archives?.get(location!.file);
      if (tree.removals && !tree.removals.has(location!.file) && next === undefined) continue;
      if (next === undefined || digest(next) !== file.hash) throw new Error(`Shared file requires updating its other configured Agent(s) together: ${file.path}`);
    }
  }
  return {
    changed,
    owns: async (path: string) => !!await locate(path),
    async apply() {
      for (const tree of replacements) {
        if (await fingerprint(tree.path) !== tree.original) throw new Error(`Skill changed during update: ${tree.path}`);
        await mkdir(dirname(tree.path),{recursive:true});
        tree.backup = await mkdtemp(join(dirname(tree.path),'.memos-skill-update-'));
        const next = join(tree.backup,'new');
        const keep = tree.files || tree.removals || tree.archives?.size;
        if (keep) {
          if (tree.removals && tree.original !== null && !(await lstat(tree.path)).isSymbolicLink())
            await cp(tree.path,next,{recursive:true,dereference:false,verbatimSymlinks:true});
          else await mkdir(next);
          for (const name of tree.removals ?? []) await rm(join(next,name),{force:true});
          for (const [name,text] of [...tree.files??[],...tree.archives??[]]) { const path=join(next,name); await mkdir(dirname(path),{recursive:true}); await writeFile(path,text,{mode:0o600}); }
          tree.next = await fingerprint(next);
        }
        if (tree.original !== null) await rename(tree.path,join(tree.backup,'old'));
        if (keep) await rename(next,tree.path);
      }
    },
    async rollback() {
      const failures: unknown[] = [];
      for (const tree of [...replacements].reverse()) if (tree.backup) try {
        const old = join(tree.backup,'old'), backup = await fingerprint(old), current = await fingerprint(tree.path);
        if (backup !== null) {
          if (current !== null && current !== tree.next && current !== tree.original) throw new Error(`Cannot roll back a concurrently modified Skill: ${tree.path}; backup: ${old}`);
          await rm(tree.path,{recursive:true,force:true}); await rename(old,tree.path);
        } else if (tree.original === null && current !== null) {
          if (current !== tree.next) throw new Error(`Cannot roll back a concurrently modified Skill: ${tree.path}`);
          await rm(tree.path,{recursive:true,force:true});
        }
        await rm(tree.backup,{recursive:true,force:true});
      } catch (error) { failures.push(error); }
      if (failures.length) throw new AggregateError(failures,'Skill rollback failed');
    },
    async finish() {
      for (const tree of replacements) if (tree.backup) try { await rm(tree.backup,{recursive:true,force:true}); }
      catch { for (const plan of plans) if (tree.owners.has(plan.id)) plan.instructions.push(`Integration updated; old Skill backup cleanup is incomplete: ${tree.backup}`); }
    },
  };
}
