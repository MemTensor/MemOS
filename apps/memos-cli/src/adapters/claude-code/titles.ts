import { constants } from 'node:fs';
import { open, readdir } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { object } from '../_shared/transcript.ts';

function titleRecord(line: string, sessionId: string): string | undefined {
    if (!line.includes('"custom-title"')) return;
    try {
        const row = object(JSON.parse(line));
        if (row.type === 'custom-title' && row.sessionId === sessionId && typeof row.customTitle === 'string')
            return row.customTitle.trim() || undefined;
    } catch { /* The last line may still be being written. */ }
}

async function readTitle(path: string, sessionId: string) {
    let file;
    try {
        file = await open(path, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0));
        const info = await file.stat();
        if (!info.isFile() || !info.size) return;
        // Claude appends the title near the end in active transcripts. Look
        // there first, then stream the snapshot for older title records.
        const size = Math.min(info.size, 64 * 1024), start = info.size - size;
        const tail = Buffer.alloc(size);
        const { bytesRead } = await file.read(tail, 0, size, start);
        const lines = tail.subarray(0, bytesRead).toString('utf8').split('\n');
        if (start) lines.shift();
        let title: string | undefined;
        for (let i = lines.length - 1; i >= 0 && !title; i--) title = titleRecord(lines[i]!, sessionId);
        if (!title && start) {
            const stream = file.createReadStream({ start: 0, end: info.size - 1, autoClose: false });
            const reader = createInterface({ input: stream, crlfDelay: Infinity });
            try { for await (const line of reader) title = titleRecord(line, sessionId) ?? title; }
            finally { reader.close(); stream.destroy(); }
        }
        if (title) return { title, titleRevision: Math.max(0, Math.trunc(info.mtimeMs)) };
    } catch { /* A missing or changing transcript can be retried on the next refresh. */ }
    finally { await file?.close(); }
}

/** Discover title metadata only for sessions already captured by MemOS. */
export async function readClaudeSessionTitles(directory: string | undefined, sessions: ReadonlyArray<{ nativeSessionId: string }>) {
    const root = join(directory ?? process.env.CLAUDE_CONFIG_DIR ?? join(homedir(), '.claude'), 'projects');
    const titles = new Map<string, { title: string; titleRevision: number }>();
    const wanted = new Map(sessions.map(session => [`${session.nativeSessionId}.jsonl`, session.nativeSessionId]));
    if (!wanted.size) return titles;
    const projects = await readdir(root, { withFileTypes: true }).catch(() => []);
    for (const project of projects) {
        if (!project.isDirectory()) continue;
        const path = join(root, project.name);
        for (const file of await readdir(path, { withFileTypes: true }).catch(() => [])) {
            const sessionId = wanted.get(file.name);
            if (!sessionId || !file.isFile()) continue;
            const result = await readTitle(join(path, file.name), sessionId);
            if (result && result.titleRevision >= (titles.get(sessionId)?.titleRevision ?? -1)) titles.set(sessionId, result);
        }
    }
    return titles;
}
