import { createHash } from 'node:crypto';
import { existsSync, readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { resourceRoot } from './paths.ts';

export const LOCAL_API_VERSION = 19;
export const SUPPORTED_API_VERSIONS = [LOCAL_API_VERSION, 18];
// Bump this before introducing a storage change that an older release cannot read.
export const STORAGE_EPOCH = 1;

let revision: string | undefined;
export function currentRuntimeRevision(): string {
    if (revision) return revision;
    const manifest = new URL('release.json', resourceRoot);
    if (existsSync(manifest)) return revision = JSON.parse(readFileSync(manifest, 'utf8')).revision;
    const hash = createHash('sha256');
    const root = fileURLToPath(resourceRoot);
    const walk = (relative: string) => {
        const directory = join(root, relative);
        if (!existsSync(directory)) return;
        for (const entry of readdirSync(directory, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
            const path = join(relative, entry.name);
            if (entry.isDirectory()) walk(path);
            else if (entry.isFile()) hash.update(path).update('\0').update(readFileSync(join(root, path))).update('\0');
        }
    };
    for (const path of ['src', 'viewer', 'skills']) walk(path);
    return revision = hash.digest('hex');
}
