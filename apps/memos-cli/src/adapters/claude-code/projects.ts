import { open, stat } from 'node:fs/promises';
import { basename, isAbsolute, resolve } from 'node:path';
import type { Project } from '../projects.ts';
import { object } from '../_shared/transcript.ts';

const clients = ['desktop', 'cli'] as const;
export type ClaudeSource = typeof clients[number];
type Header = { root?: string; source?: ClaudeSource };
type CachedHeader = { ino: number; size: number; mtimeMs: number; header: Header };

// The first launch marker can follow several metadata records. Never read the
// conversation to classify it, or reclassify a session after a client resumes it.
async function readHeader(path: string, buffer: Buffer): Promise<Header> {
  const file = await open(path, 'r');
  try {
    const result: Header = {};
    let start = 0, offset = 0;
    while (offset < buffer.length) {
      const { bytesRead } = await file.read(buffer, offset, Math.min(8192, buffer.length - offset), offset);
      offset += bytesRead;
      const chunk = buffer.subarray(0, offset);
      while (start < offset) {
        const end = chunk.indexOf(10, start);
        if (end < 0 && bytesRead && offset < buffer.length) break;
        const line = chunk.toString('utf8', start, end < 0 ? offset : end);
        start = end < 0 ? offset : end + 1;
        let row;
        try { row = object(JSON.parse(line)); } catch { continue; }
        if (row.isSidechain === true) return {};
        if (!result.root && typeof row.cwd === 'string' && isAbsolute(row.cwd)) result.root = resolve(row.cwd);
        if (!result.source) {
          if (row.clientPlatform === 'desktop_app' || row.entrypoint === 'claude-desktop' || row.entrypoint === 'claude-desktop-3p')
            result.source = 'desktop';
          else if (row.entrypoint === 'cli') result.source = 'cli';
        }
        if (result.root && result.source) return result;
      }
      if (!bytesRead) break;
    }
    return result;
  } finally { await file.close(); }
}

/** Service-local metadata only. Replace the snapshot to drop deleted files. */
export class ClaudeProjectHeaders {
  private cache = new Map<string, CachedHeader>();

  async scan(paths: string[]): Promise<Project[]> {
    const next = new Map<string, CachedHeader>();
    const sources = new Map<string, Set<ClaudeSource>>();
    // Different directories can have the same encoded bucket name. Read one
    // bounded header per changed file, with a fixed number of files in flight.
    const queue = paths.values();
    const worker = async () => {
      const buffer = Buffer.allocUnsafe(65536);
      for (const path of queue) {
        try {
          const { ino, size, mtimeMs } = await stat(path);
          const previous = this.cache.get(path);
          const header = previous && previous.ino === ino && previous.size === size && previous.mtimeMs === mtimeMs
            ? previous.header : await readHeader(path, buffer);
          next.set(path, { ino, size, mtimeMs, header });
          if (!header.root) continue;
          const seen = sources.get(header.root) ?? new Set<ClaudeSource>();
          if (header.source) seen.add(header.source);
          sources.set(header.root, seen);
        } catch { /* A session may disappear or become unreadable during discovery. */ }
      }
    };
    await Promise.all(Array.from({ length: Math.min(paths.length, 4) }, worker));
    this.cache = next;
    return Array.from(sources, ([root, seen]) => ({
      name: basename(root) || root, root, claudeSources: clients.filter(source => seen.has(source)),
    })).sort((a, b) => a.root.localeCompare(b.root));
  }
}
