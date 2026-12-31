import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { lstat, open } from 'node:fs/promises';
import { withDeadline } from '../adapters/_shared/deadline.ts';

export const viewerAssets = ['index.html', 'app.js', 'view.js', 'i18n.js', 'topic-pager.js', 'style.css', 'markdown-it.js'] as const;
export const viewerUnavailable = Buffer.from('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>MemOS Viewer</title>' +
        '<h1>Viewer 资源不可用</h1><p>请稍后刷新。若仍无法打开，请运行 <code>memos doctor</code>，按诊断结果检查安装或重启服务。</p></html>');
export const maxViewerAssetBytes = 4 * 1024 * 1024;

export function validViewerAsset(name: string, content: string): boolean {
    return !!content.trim() && (name === 'index.html'
        ? /<script\b[^>]*\bsrc=["'](?:\.?\/)?app\.js(?:[?#][^"']*)?["']/i.test(content)
        : !/^\s*</.test(content));
}

export function viewerAssetInfo(content: Buffer) {
    return { bytes: content.length, sha256: createHash('sha256').update(content).digest('hex') };
}

// Keep failed validation distinct from an I/O failure or preload timeout.
export class InvalidViewerAsset extends Error {}

async function readRegularFile(path: URL) {
    // Reject links and devices before opening. O_NONBLOCK also prevents a swapped FIFO from blocking open.
    const stat = await lstat(path);
    if (!stat.isFile() || !stat.size || stat.size > maxViewerAssetBytes) throw new InvalidViewerAsset('Invalid Viewer file');
    const handle = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    try {
        const opened = await handle.stat();
        if (!opened.isFile() || opened.dev !== stat.dev || opened.ino !== stat.ino || opened.size !== stat.size)
            throw new Error('Viewer file changed during preload');
        const content = Buffer.alloc(stat.size + 1);
        let offset = 0;
        while (offset < content.length) {
            const { bytesRead } = await handle.read(content, offset, content.length - offset, offset);
            if (!bytesRead) break;
            offset += bytesRead;
        }
        if (offset !== stat.size) throw new InvalidViewerAsset('Viewer file length mismatch');
        return content.subarray(0, offset);
    } finally { await handle.close(); }
}

export async function loadViewerAssets(root: URL, pending?: Set<Promise<unknown>>): Promise<ReadonlyMap<string, Buffer>> {
    const deadline = Date.now() + 3000;
    const within = <T>(task: () => Promise<T>) => withDeadline(Math.min(deadline, Date.now() + 1000), () => {
        // A deadline or a failed sibling stops waiting, not the underlying file operation.
        const read = task();
        pending?.add(read);
        return read.finally(() => pending?.delete(read));
    });
    const manifest = await within(async () => {
        if (!(await lstat(new URL('viewer', root))).isDirectory()) throw new InvalidViewerAsset('Invalid Viewer directory');
        const release = await readRegularFile(new URL('release.json', root)).catch(error => {
            if (error.code !== 'ENOENT') throw error;
        });
        // Source trees and older releases have no asset manifest.
        if (!release) return;
        const data = JSON.parse(release.toString('utf8'));
        if (!data || typeof data !== 'object' || Array.isArray(data)) throw new InvalidViewerAsset('Invalid Viewer manifest');
        const revision = root.pathname.match(/\/dist\/releases\/([a-f0-9]{64})\/$/)?.[1];
        if (revision && data.revision !== revision) throw new InvalidViewerAsset('Viewer release mismatch');
        if ('viewer' in data && !data.viewer) throw new InvalidViewerAsset('Invalid Viewer manifest');
        return data.viewer;
    });
    const assets = new Map<string, Buffer>();
    for (let index = 0; index < viewerAssets.length; index += 2) {
        await Promise.all(viewerAssets.slice(index, index + 2).map(name => within(async () => {
            const path = name === 'markdown-it.js' && !manifest && import.meta.url.endsWith('.ts')
                ? new URL(import.meta.resolve('markdown-it/browser'))
                : new URL('viewer/' + name, root);
            const content = await readRegularFile(path);
            const expected = manifest?.[name];
            if (!validViewerAsset(name, content.toString('utf8')) ||
                (manifest && (expected?.bytes !== content.length || expected.sha256 !== viewerAssetInfo(content).sha256)))
                throw new InvalidViewerAsset('Invalid Viewer asset: ' + name);
            assets.set(name, content);
        })));
    }
    return assets;
}
