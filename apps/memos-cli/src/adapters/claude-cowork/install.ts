import { execFile } from 'node:child_process';
import { lstat, readdir, realpath } from 'node:fs/promises';
import { homedir } from 'node:os';
import { basename, dirname, join, relative, sep } from 'node:path';
import { promisify } from 'node:util';
import { digest, installPath, ownedFiles, readText, type InstallPlan } from '../_shared/install-files.ts';
import { object } from '../_shared/transcript.ts';
import { accounts, json } from './projects.ts';

const name = 'memos-project-memory';
export const preToolMatcher = new RegExp('^mcp__plugin_' + name + '_memos__');
const marketplace = 'local-desktop-app-uploads';
const id = name + '@' + marketplace;

function record(value: unknown, path: string) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid Cowork configuration: ' + path);
  return value as Record<string, unknown>;
}

async function read(path: string) {
  const text = await readText(path);
  return text === null ? {} : record(JSON.parse(text), path);
}

function matches(directory: string, uuid: unknown) {
  return typeof uuid === 'string' && (directory === uuid ||
    (/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(uuid) && directory === uuid.slice(0,8).toLowerCase()));
}

// Desktop may shorten both UUIDs. Never infer the signed-in account from folder mtimes.
async function activeAccount(home: string) {
  const support = join(home, 'Library/Application Support');
  const mode = (await read(join(support, 'Claude-3p/claude_desktop_config.json'))).deploymentMode;
  const candidates: string[] = [];
  let appName: string | undefined, config: Record<string, unknown> = {};
  for await (const {dir, key: [app, user, org]} of accounts(home)) {
    if (mode === '1p' && app !== 'Claude' || mode === '3p' && app !== 'Claude-3p') continue;
    if (appName !== app) {
      appName = app;
      config = await read(join(support, app, 'config.json'));
    }
    if (!matches(user, config.lastKnownAccountUuid)) continue;
    if (config.lastActiveOrgUuid && !matches(org, config.lastActiveOrgUuid)) continue;
    candidates.push(dir);
  }
  if (candidates.length !== 1) return;
  const dir = candidates[0];
  if (await realpath(dir) !== join(await realpath(home), relative(home, dir))) throw new Error('Linked Cowork account directory');
  return dir;
}

async function permitsUpload(dir: string, home: string) {
  const desktop = dirname(dirname(dirname(dir)));
  const library = join(desktop, 'configLibrary');
  const {appliedId} = await read(join(library, '_meta.json'));
  const settings = [await read(join(desktop, 'claude_desktop_config.json'))];
  if (appliedId) {
    if (typeof appliedId !== 'string' || !/^[a-f0-9-]{36}$/i.test(appliedId)) return false;
    const config = await read(join(library, appliedId + '.json'));
    if (!Object.keys(config).length) return false;
    settings.push(config);
  }
  if (home === homedir() && process.platform === 'darwin') {
    for (const base of ['/Library/Managed Preferences', join('/Library/Managed Preferences', basename(home)), '/Library/Preferences']) {
      const path = join(base, 'com.anthropic.claudefordesktop.plist');
      if (await lstat(path).catch(error => { if (error.code !== 'ENOENT') throw error; })) {
        const {stdout} = await promisify(execFile)('/usr/bin/plutil', ['-convert', 'json', '-o', '-', path]);
        settings.push(record(JSON.parse(stdout), path));
      }
    }
  }
  return settings.every(config => config.userPluginUploadsEnabled !== false && object(config.plugins).userPluginUploadsEnabled !== false &&
    config.skillScanningEnabled !== true && object(config.workspace).skillScanningEnabled !== true &&
    !config.bootstrapUrl && !object(config.bootstrap).url);
}

function pluginRoot(dir: string) {
  const group = basename(dirname(dirname(dirname(dir)))) === 'Claude-3p' ? 'uploads' : 'marketplaces';
  return join(dir, 'cowork_plugins', group, marketplace, name);
}

export async function pluginEnabled(home = homedir()) {
  const dir = await activeAccount(home);
  if (!dir) return false;
  const settings = await json(join(dir, 'cowork_settings.json'));
  if (object(settings?.enabledPlugins)[id] !== true) return false;
  const installed = await json(join(dir, 'cowork_plugins/installed_plugins.json'));
  const rows = object(installed?.plugins)[id];
  if (!Array.isArray(rows)) return false;
  for (const row of rows) {
    const path = object(row).installPath;
    if (row?.scope !== 'user' || typeof path !== 'string' || !path.startsWith(join(dir,'cowork_plugins') + sep) || path !== join(path)) continue;
    const hook = join(path,'hooks/hooks.json');
    if (await realpath(hook).catch(() => undefined) === join(await realpath(dir), relative(dir,hook)) &&
      (await lstat(hook)).isFile()) return true;
  }
  return false;
}

// Keep the shared Desktop JSON files in the installer's existing commit and rollback.
async function document(plan: InstallPlan, path: string) {
  const before = await readText(path);
  const value = before === null ? {} : record(JSON.parse(before), path);
  const original = JSON.stringify(value);
  return {value, save() {
    if (original !== JSON.stringify(value)) plan.configs.push({path, before, text:JSON.stringify(value,null,2) + '\n'});
  }};
}

export async function prepare(plan: InstallPlan, home: string) {
  const {manifest,previous} = plan;
  const staged = join(home, '.memos-project-memory/plugins', plan.id);
  const files: Array<{path: string; hash: string}> = [];
  if (manifest) {
    const path = join(staged, '.claude-plugin/plugin.json');
    const text = JSON.stringify({name, description:'Project memory for Claude Cowork'},null,2) + '\n';
    plan.writes.push({path,text});
    files.push({path,hash:digest(text)});
    manifest.files = files;
  }
  const prior = previous.coworkAccount;
  const dir = await activeAccount(home);
  if (prior && prior !== dir) throw new Error('Cowork account changed. Select the original account before updating its integration.');
  if (!dir) {
    plan.instructions.push('Open Cowork and select an account before updating the integration.');
    return;
  }
  if (manifest && !await permitsUpload(dir,home)) {
    if (prior) throw new Error('Cowork policy requires installation through the host.');
    plan.instructions.push('Cowork policy requires installation through the host.');
    return;
  }

  const root = pluginRoot(dir), market = dirname(root), plugins = join(dir,'cowork_plugins');
  const canonical = await realpath(dir);
  const check = async (path:string) => {
    if (!path.startsWith(dir+sep) || await installPath(path) !== join(canonical,relative(dir,path)))
      throw new Error('Invalid Cowork installation path: ' + path);
  };
  const registryFile = async (path:string) => { await check(path); return document(plan,path); };
  const installed = await registryFile(join(plugins,'installed_plugins.json'));
  const settings = await registryFile(join(dir,'cowork_settings.json'));
  const rows = record(installed.value.plugins ??= {},'installed_plugins.json');
  const flags = record(settings.value.enabledPlugins ??= {},'cowork_settings.json');
  const entries = rows[id] ?? [];
  if (!Array.isArray(entries)) throw new Error('Invalid Cowork plugin registration');
  const installedRow = entries.find(item => item?.scope === 'user');
  if (installedRow && installedRow.installPath !== root) {
    if (prior) throw new Error('Cowork plugin location changed.');
    return;
  }
  if (!manifest && !prior && !installedRow) return;
  const owned = ownedFiles(previous).filter(file => file.path.startsWith(root+sep));
  for (const file of owned) await check(file.path);
  if (manifest && prior && !installedRow) {
    // A removal in Desktop takes precedence over the next unattended deployment.
    manifest.coworkAccount = prior;
    return;
  }

  const listing = await registryFile(join(market,'.claude-plugin/marketplace.json'));
  const catalog = listing.value.plugins ?? [];
  if (!Array.isArray(catalog) || listing.value.name !== undefined && listing.value.name !== marketplace)
    throw new Error('Invalid Cowork upload marketplace');
  const index = catalog.findIndex(item => item?.name === name);
  if (!prior) {
    // Older resets left the registration and empty subdirectories behind.
    await check(root);
    const contents = await readdir(root,{recursive:true,withFileTypes:true}).catch(error => {
      if (error.code !== 'ENOENT') throw error;
      return [];
    });
    if (contents.some(entry => !entry.isDirectory()) || (index >= 0 && catalog[index].source !== './'+name) ||
        Object.keys(rows).some(key => key.startsWith(name+'@') && key !== id)) {
      plan.instructions.push('Cowork already has a plugin with this name. Its installation was preserved.');
      return;
    }
  }
  if (!manifest) {
    if (installedRow) {
      const rest = entries.filter(item => item !== installedRow);
      if (rest.length) rows[id] = rest; else delete rows[id];
      delete flags[id];
    }
    if (index >= 0 && catalog[index].source === './'+name) catalog.splice(index,1);
    settings.save(); installed.save(); listing.save();
    return;
  }

  const known = await registryFile(join(plugins,'known_marketplaces.json'));
  const existing = known.value[marketplace];
  if (existing && object(existing).installLocation !== market) throw new Error('Cowork uses another upload location.');
  const bundle = [...plan.writes,...plan.configs].map(({path,text}) => {
    if (!path.startsWith(staged+sep)) throw new Error('Unexpected Cowork package location: '+path);
    return {path:join(root,relative(staged,path)),text};
  });
  for (const file of bundle) await check(file.path);
  const copies = bundle.map(file => ({path:file.path,hash:digest(file.text)}));
  plan.writes.push(...bundle);
  files.push(...copies);
  manifest.coworkAccount = dir;
  const now = new Date().toISOString();
  const version = String(manifest.pluginVersion);
  known.value[marketplace] ??= {source:{source:'directory',path:market},installLocation:market,lastUpdated:now};
  if (!listing.value.name) Object.assign(listing.value,{name:marketplace,version:'1.0.0',owner:{name:'Local User'}});
  listing.value.plugins = catalog;
  const item = {name,version,source:'./'+name};
  if (index < 0) catalog.push(item); else Object.assign(catalog[index],item);
  if (!installedRow) {
    entries.push({scope:'user',installPath:root,version,installedAt:now,lastUpdated:now});
    rows[id] = entries;
  } else if (installedRow.version !== version || JSON.stringify(owned) !== JSON.stringify(copies)) {
    Object.assign(installedRow,{version,lastUpdated:now});
  }
  flags[id] ??= true;
  listing.save(); known.save(); installed.save(); settings.save();
}
