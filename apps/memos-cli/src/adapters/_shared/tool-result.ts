import { isDeepStrictEqual } from 'node:util';
import { plainToolText } from './message-content.ts';
import { object } from './transcript.ts';

type Fields = Record<string, unknown>;
export const only = (row: Fields, keys: string[]) => Object.keys(row).every(key => keys.includes(key));

// Adapter-generated JSON is compact. Refuse lossy parses, including duplicate keys
// and rounded integers. Never walk into an arbitrary tool's business JSON.
export function encoded(text: string, formatted = false): unknown {
    try {
        const value: unknown = JSON.parse(text);
        const canonical = JSON.stringify(value);
        if (canonical === text) return value;
        // Ignore only whitespace outside JSON strings. Comparing the lexical
        // tokens still rejects duplicate keys and rounded numeric literals.
        if (formatted && canonical === text.replace(/"(?:[^"\\]|\\.)*"|[ \t\r\n]+/g,
            token => token.startsWith('"') ? token : '')) return value;
    } catch { /* Plain or truncated text is already the best available evidence. */ }
}

export function mcpText(value: unknown): string | undefined {
    if (Array.isArray(value)) return plainToolText(value);
    const result = object(value);
    if (!only(result, ['content', 'isError', 'structuredContent']) ||
        (result.isError !== undefined && result.isError !== false)) return;
    const text = plainToolText(result.content);
    if (text === undefined) return;
    if (result.structuredContent !== undefined) {
        try {
            if (!isDeepStrictEqual(encoded(text, true), result.structuredContent)) return;
        } catch { return; } // Excessively deep data cannot establish equivalence.
    }
    return text;
}

// Insert a complete JSON stdout verbatim, preserving its whitespace and numeric
// literals. Keep command metadata and exit status separate from the output.
export function shellOutput(metadata: Fields, stdout: string): string | undefined {
    if (/^\s*[{\[]/.test(stdout)) {
        try {
            JSON.parse(stdout);
            return JSON.stringify(metadata).slice(0, -1) + ',"output":' + stdout + '}';
        } catch { /* Mixed output, including diagnostic lines, stays text. */ }
    }
}

export function mcpName(name:string) {
    return /^(?:mcp__|mcp[.:/]|memos__)/i.test(name);
}
