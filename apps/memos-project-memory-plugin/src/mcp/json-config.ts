/** Keep offsets while removing JSONC comments and trailing commas for validation. */
function sanitized(text: string, trailingCommas = true) {
    const chars = text.split('');
    let quoted = false;
    for (let i = 0; i < chars.length; i++) {
        if (quoted) { if (chars[i] === '\\') i++; else if (chars[i] === '"') quoted = false; continue; }
        if (chars[i] === '"') { quoted = true; continue; }
        if (chars[i] !== '/') continue;
        if (chars[i + 1] === '/') {
            while (i < chars.length && chars[i] !== '\n') chars[i++] = ' ';
        } else if (chars[i + 1] === '*') {
            chars[i++] = ' '; chars[i++] = ' ';
            while (i < chars.length && !(chars[i] === '*' && chars[i + 1] === '/')) chars[i++] = ' ';
            if (i === chars.length) throw new Error('Unclosed MCP configuration comment');
            chars[i] = ' '; chars[++i] = ' ';
        }
    }
    if (!trailingCommas) return chars.join('');
    quoted = false;
    for (let i = 0; i < chars.length; i++) {
        if (quoted) { if (chars[i] === '\\') i++; else if (chars[i] === '"') quoted = false; continue; }
        if (chars[i] === '"') { quoted = true; continue; }
        if (chars[i] !== ',') continue;
        let next = i + 1;
        while (/\s/.test(chars[next] ?? '') && next < chars.length) next++;
        if (chars[next] === '}' || chars[next] === ']') chars[i] = ' ';
    }
    return chars.join('');
}
export function parseMcpJson(text: string | null): Record<string, any> {
    const value = JSON.parse(sanitized(text ?? '{}'));
    if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('MCP configuration must be a JSON object');
    return value;
}
function skipSpace(text: string, index: number) {
    while (index < text.length && /\s/.test(text[index]!)) index++;
    return index;
}
function valueEnd(text: string, start: number) {
    let depth = 0, quoted = false;
    for (let i = start; i < text.length; i++) {
        const char = text[i];
        if (quoted) { if (char === '\\') i++; else if (char === '"') quoted = false; continue; }
        if (char === '"') { quoted = true; continue; }
        if (char === '{' || char === '[') depth++;
        if (char === '}' || char === ']') { if (!depth) return i; if (--depth === 0) return i + 1; }
        if (!depth && char === ',') return i;
    }
    return text.length;
}
interface Property { key: string; start: number; valueStart: number; end: number; comma: number }
function properties(text: string, start: number): Property[] {
    const rows: Property[] = [];
    let index = skipSpace(text, start + 1);
    while (text[index] !== '}' && index < text.length) {
        const keyStart = index++;
        while (text[index] !== '"' && index < text.length) { if (text[index] === '\\') index++; index++; }
        const key = JSON.parse(text.slice(keyStart, ++index));
        index = skipSpace(text, index) + 1;
        const valueStart = skipSpace(text, index);
        let end = valueEnd(text, valueStart);
        while (/\s/.test(text[end - 1] ?? '')) end--;
        index = skipSpace(text, end);
        const comma = text[index] === ',' ? index : -1;
        rows.push({ key, start: keyStart, valueStart, end, comma });
        index = skipSpace(text, comma >= 0 ? comma + 1 : index);
        if (rows.filter(row => row.key === key).length > 1) throw new Error('Duplicate MCP configuration key: ' + key);
    }
    return rows;
}
/** Change one property, retaining unrelated formatting and comments in the host's JSON/JSONC file. */
export function patchMcpJson(text: string | null, keys: string[], entry: unknown, remove = false): string {
    const original = text ?? '{}';
    parseMcpJson(original);
    // Only comments are blanked here. JSONC trailing commas remain useful when inserting a member.
    const clean = sanitized(original, false);
    let start = skipSpace(clean, 0);
    for (let depth = 0; depth < keys.length; depth++) {
        const rows = properties(clean, start), property = rows.find(row => row.key === keys[depth]);
        if (!property) {
            if (remove) return original;
            let value = entry;
            for (let i = keys.length - 1; i > depth; i--) value = { [keys[i]!]: value };
            const end = valueEnd(clean, start) - 1;
            const last = rows.at(-1);
            const comma = last && last.comma < 0 ? ',' : '';
            return original.slice(0, end) + comma + '\n' + JSON.stringify(keys[depth]) + ': ' + JSON.stringify(value, null, 2) + '\n' + original.slice(end);
        }
        if (depth < keys.length - 1) {
            if (clean[property.valueStart] !== '{') throw new Error('Invalid MCP configuration section: ' + keys[depth]);
            start = property.valueStart; continue;
        }
        if (!remove) {
            if (JSON.stringify(JSON.parse(sanitized(original.slice(property.valueStart, property.end)))) === JSON.stringify(entry)) return original;
            return original.slice(0, property.valueStart) + JSON.stringify(entry, null, 2) + original.slice(property.end);
        }
        let from = property.start, to = property.end;
        if (property.comma >= 0) to = property.comma + 1;
        else if (rows.length > 1) {
            const previous = rows[rows.indexOf(property) - 1]!;
            from = previous.comma;
        }
        return original.slice(0, from) + original.slice(to);
    }
    return original;
}
