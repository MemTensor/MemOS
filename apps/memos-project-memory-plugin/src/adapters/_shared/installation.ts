import { readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { profiles } from '../registry.ts';
import type { AdapterProfile } from '../types.ts';

// Installation belongs to the Agent home, independently of MEMOS_PM_DATA_DIR.
export function manifestPath(profile: AdapterProfile, home: string): string {
 return join(home, '.memos-project-memory', 'adapters', `${profile.id}.json`);
}

export function adapterConfigured(agentType: string, home = homedir()): boolean {
 const profile = profiles.find(profile => profile.agentId === agentType);
 if (!profile) return false;
 try {
  const manifest = JSON.parse(readFileSync(manifestPath(profile, home), 'utf8'));
  return !!manifest && typeof manifest === 'object' && !Array.isArray(manifest)
   && Object.keys(manifest).length > 0 && manifest.installed !== false;
 } catch { return false; }
}
