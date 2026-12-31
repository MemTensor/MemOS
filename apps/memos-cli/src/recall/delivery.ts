import { randomUUID } from 'node:crypto';
import { lstatSync } from 'node:fs';
import { lstat, mkdir, open, readdir, unlink } from 'node:fs/promises';
import { join } from 'node:path';

const inlineLimit = 8_000;
const previewLimit = 3_000;
const lifetime = 24 * 60 * 60 * 1000;
const filename = /^memos-recall-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.txt$/;

async function privateDirectory(directory: string): Promise<boolean> {
    const stat = await lstat(directory);
    return stat.isDirectory() && (process.platform === 'win32' || (stat.uid === process.getuid?.() && !(stat.mode & 0o077)));
}

export async function pruneRecallFiles(directory: string): Promise<void> {
    try {
        if (!await privateDirectory(directory)) return;
        const cutoff = Date.now() - lifetime;
        for (const name of await readdir(directory)) {
            if (!filename.test(name)) continue;
            const path = join(directory, name);
            try {
                const file = await lstat(path);
                if (file.isFile() && file.mtimeMs < cutoff) await unlink(path);
            } catch { /* Retry on the next maintenance pass. */ }
        }
    } catch { /* The directory is created only for oversized recalls. */ }
}

function preview(content: string): string {
    // Formatted continuation lines are indented. Keep each category visible even
    // when the first match alone would consume the entire preview.
    const groups = content.split(/\n\n(?=(?:个人记忆\n|项目记忆\n)?[A-Za-z ]+ \(\d+\)\n)/, 12);
    const limit = Math.floor(previewLimit / groups.length) - 3;
    return groups.map(group => group.length <= limit ? group
        : group.slice(0, limit).replace(/[\uD800-\uDBFF]$/, '') + '…').join('\n\n');
}

export function recallText(content: string, file?: string): string {
    if (!file) return content;
    try {
        if (lstatSync(file).isFile())
            return 'Memory preview. Read the full results if needed from ' + JSON.stringify(file) + '\n\n' + content;
    } catch { /* A cached turn can outlive its file. */ }
    return 'Memory preview only. Full results are unavailable. Use `memos search` if needed.\n\n' + content;
}

export async function deliverRecall(directory: string, content: string): Promise<{ content: string; file?: string }> {
    if (content.length <= inlineLimit) return { content };
    const excerpt = preview(content);
    const path = join(directory, 'memos-recall-' + randomUUID() + '.txt');
    try {
        await mkdir(directory, { recursive: true, mode: 0o700 });
        if (!await privateDirectory(directory)) throw new Error('Unsafe recall directory');
        const file = await open(path, 'wx', 0o600);
        try {
            try { await file.writeFile(content); }
            finally { await file.close(); }
        } catch (error) {
            await unlink(path).catch(() => {});
            throw error;
        }
        return { content: excerpt, file: path };
    } catch {
        return { content: 'Memory preview only. Full results could not be saved. Use `memos search` if needed.\n\n' + excerpt };
    }
}
