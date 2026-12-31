import { constants } from 'node:fs';
import { open, realpath } from 'node:fs/promises';
import { extname, isAbsolute, relative, resolve, sep } from 'node:path';
import { PayloadTooLarge } from '../adapters/_shared/payload-limit.ts';

const formats = new Map(Object.entries({
    jpg: 'image/jpeg', jpeg: 'image/jpeg', png: 'image/png',
    txt: 'text/plain', pdf: 'application/pdf', doc: 'application/msword',
    docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    json: 'application/json', md: 'text/markdown', xml: 'application/xml',
}));

export interface AttachmentOptions { cwd: string; restrictToRoot?: boolean; absolutePathsOnly?: boolean }

function mimeFor(name: string): string {
    const mime = formats.get(extname(name).slice(1).toLowerCase());
    if (!mime) throw new Error('Attachment needs a supported extension: ' + [...formats.keys()].join(', '));
    return mime;
}

/** Classify by the URL path only. Preserve the original signed URL and never fetch it locally. */
export async function attachmentSource(path: string, options: AttachmentOptions, remaining: number) {
    if (/^https?:\/\//i.test(path)) {
        const url = URL.parse(path);
        if (!url?.hostname) throw new Error('Invalid attachment URL');
        return { mime: mimeFor(url.pathname), value: path };
    }
    if (/^[a-z][a-z0-9+.-]*:/i.test(path) && !isAbsolute(path))
        throw new Error('Use an HTTP(S) URL or a local file path for each attachment');
    if (options.restrictToRoot && !isAbsolute(options.cwd)) throw new Error('MCP requires a local project directory');
    if (options.absolutePathsOnly && !isAbsolute(path)) throw new Error('Native attachments require an absolute file path');
    const mime = mimeFor(path);
    try {
        const target = await realpath(resolve(options.cwd, path));
        if (options.restrictToRoot) {
            const rel = relative(await realpath(options.cwd), target);
            if (isAbsolute(rel) || rel === '..' || rel.startsWith('..' + sep))
                throw new Error('MCP attachment must be inside the current project');
        }
        const file = await open(target, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
        try {
            const stat = await file.stat();
            if (!stat.isFile() || !stat.size) throw new Error('Attachment must be a nonempty regular file');
            const prefix = 'data:' + mime + ';base64,';
            if (prefix.length + 4 * Math.ceil(stat.size / 3) > remaining) throw new PayloadTooLarge('Encoded attachments');
            const data = Buffer.alloc(stat.size);
            const { bytesRead } = await file.read(data);
            if (bytesRead !== stat.size) throw new Error('Attachment changed while reading');
            return { mime, value: prefix + data.toString('base64') };
        } finally { await file.close(); }
    } catch (error) {
        if (error instanceof PayloadTooLarge) throw error;
        if (error instanceof Error && 'code' in error) throw new Error('Cannot read attachment (' + error.code + ')');
        throw error;
    }
}
