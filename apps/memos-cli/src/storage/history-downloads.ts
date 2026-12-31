import { createHash } from 'node:crypto';
import type { DatabaseSync } from 'node:sqlite';
import type { Message } from '../adapters/types.ts';
import { object } from '../adapters/_shared/transcript.ts';

type Owner = { agentType: string; nativeSessionId: string };
type Matches = Map<string, number>;

// The envelope and its data are the JSON and text renderings of a successful
// read. Ignore object key order and pretty printing, never array order or text.
function digest(value: unknown): string {
    const body = JSON.stringify(value, (_, item) => item && typeof item === 'object' && !Array.isArray(item)
        ? Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]])) : item);
    return createHash('sha256').update(body).digest('hex');
}

export function rememberHistoryDownload(db: DatabaseSync, owner: Owner, result: { data: unknown }) {
    const data = object(result.data);
    const payload = object(data.data ?? data);
    const rows = payload.message_detail_list ?? payload.messages ?? payload.message_list;
    if (!Array.isArray(rows) || !rows.length) return;
    const insert = db.prepare(`INSERT OR REPLACE INTO history_downloads
        (agentType,nativeSessionId,digest,messageCount,createdAt) VALUES (?,?,?,?,?)`);
    const now = new Date().toISOString();
    for (const value of new Set([result, data, payload, rows]))
        insert.run(owner.agentType, owner.nativeSessionId, digest(value), rows.length, now);
}

// Find a complete JSON value inside stdout. Brackets inside strings, including
// quoted code and escaped tool results, cannot terminate the candidate.
function endOfValue(text: string, start: number) {
    let depth = 0, quoted = false;
    for (let i = start; i < text.length; i++) {
        const c = text[i];
        if (quoted && c === '\\') { i++; continue; }
        if (c === '"') {
            quoted = !quoted;
            if (!quoted && !depth) return i + 1;
        }
        if (quoted) continue;
        if (c === '{' || c === '[') depth++;
        if ((c === '}' || c === ']') && --depth === 0) return i + 1;
    }
    return -1;
}

// Only change the matched span. Never infer an operation from a shell command,
// discard a whole mixed result, or unescape arbitrary user/assistant messages.
function projectText(text: string, matches: Matches, depth = 0, insideJson = false): string {
    if (depth > 6 || !text.includes('{')) return text;
    // Inside a JSON wrapper, skip complete string tokens (including keys). Copy
    // sibling values verbatim: stringifying the wrapper could round large IDs.
    const starts = insideJson ? /["{\[]/g : /\{\s*"|\[\s*[\[{"]|"(?=\s*[\[{])/g;
    let output = '', cursor = 0;
    for (let start; (start = starts.exec(text));) {
        const end = endOfValue(text, start.index);
        if (end < 0) break;
        starts.lastIndex = end;
        const raw = text.slice(start.index, end);
        if (!raw.includes('{')) continue;
        let value: unknown;
        try { value = JSON.parse(raw); } catch { continue; }
        let replacement: string;
        if (typeof value === 'string') {
            if (insideJson && /^\s*:/.test(text.slice(end))) continue;
            const next = projectText(value, matches, depth + 1);
            if (next === value) continue;
            replacement = JSON.stringify(next);
        } else {
            let count: number | undefined;
            try { count = matches.get(digest(value)); }
            catch { continue; } // Extremely deep, unrelated JSON must not break upload.
            if (count) {
                replacement = JSON.stringify({ type: 'memos_history_read', message_count: count });
            } else {
                const inner = raw.slice(1, -1);
                const next = projectText(inner, matches, depth + 1, true);
                if (next === inner) continue;
                replacement = raw[0] + next + raw.at(-1);
            }
        }
        output += text.slice(cursor, start.index) + replacement;
        cursor = end;
    }
    return cursor ? output + text.slice(cursor) : text;
}

export function projectHistoryDownloads<T extends {message?: unknown; previousToolMessage?: Message; originSessionId?: unknown}>(
    db: DatabaseSync, owner: Owner, rows: T[],
): T[] {
    const scopes = new Map<string, Matches>();
    return rows.map(row => {
        const message = row.message as Message;
        const previous = row.previousToolMessage;
        if (message.role !== 'tool' || typeof message.content !== 'string' ||
            (!message.content.includes('{') && !previous)) return row;
        const native = typeof row.originSessionId === 'string' ? row.originSessionId : owner.nativeSessionId;
        let matches = scopes.get(native);
        if (!matches) {
            const found = db.prepare('SELECT digest,messageCount FROM history_downloads WHERE agentType=? AND nativeSessionId=?')
                .all(owner.agentType, native);
            matches = new Map(found.map(item => [String(item.digest), Number(item.messageCount)]));
            scopes.set(native, matches);
        }
        if (!matches.size) return row;
        const content = projectText(message.content, matches);
        // Historical receipts were computed after this same suppression pass.
        if (previous && typeof previous.content === 'string') {
            const prior = projectText(previous.content, matches);
            if (prior !== previous.content) return { ...row, message: { ...message, content },
                previousToolMessage: { ...previous, content: prior } };
        }
        return content === message.content ? row : { ...row, message: { ...message, content } };
    });
}
