import { closeSync, constants, fstatSync, openSync, readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { profiles } from '../registry.ts';
import type { AdapterProfile } from '../types.ts';

// Installation belongs to the Agent home, independently of MEMOS_PM_DATA_DIR.
export function manifestPath(profile: AdapterProfile, home: string): string {
 return join(home, '.memos-project-memory', 'adapters', `${profile.id}.json`);
}

export function adapterConfigured(agentType: string, home = homedir()): boolean {
 return !!captureInstallation(agentType,home);
}

export function captureInstallation(agentType: string, home = homedir()) {
 const profile = profiles.find(profile => profile.agentId === agentType);
 if (!profile) return;
 try {
  const path = manifestPath(profile,home);
  const fd = openSync(path, constants.O_RDONLY | constants.O_NONBLOCK);
  let manifest, info;
  try {
   info = fstatSync(fd);
   if (!info.isFile()) return;
   manifest = JSON.parse(readFileSync(fd, 'utf8'));
  } finally { closeSync(fd); }
  if (manifest && typeof manifest === 'object' && !Array.isArray(manifest)
   && Object.keys(manifest).length > 0 && manifest.installed !== false) {
   const instant = Date.parse(manifest.installedAt);
   return { installedAt: Number.isFinite(instant) ? new Date(instant).toISOString() : info.birthtime.toISOString() };
  }
 } catch { return; }
}
