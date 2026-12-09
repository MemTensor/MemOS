import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

const defaultKeys = new Set(['conversation_id', 'framework', 'agent_id', 'app_id', 'run_id', 'multi_view_enabled']);

/** Read the two-level scalar YAML written by the original CLI without executing YAML tags. */
export function cloudCliConfiguration(home: string): { apiKey?: string; baseUrl?: string; defaults: Record<string, unknown> } {
    const path = join(home, '.memos', 'config.yaml');
    const result: { apiKey?: string; baseUrl?: string; defaults: Record<string, unknown> } = { defaults: {} };
    if (!existsSync(path)) return result;
    let section = '';
    for (const line of readFileSync(path, 'utf8').split(/\r?\n/)) {
        if (!line.trim() || /^\s*#/.test(line) || line.trim() === '---') continue;
        const heading = /^(platform|defaults):\s*(?:#.*)?$/.exec(line);
        if (heading) { section = heading[1]!; continue; }
        if (/^\S/.test(line)) { section = ''; continue; }
        const entry = /^\s+([a-z_]+):\s*(.*?)\s*$/.exec(line);
        if (!entry) continue;
        const [, key, raw] = entry;
        if (!(section === 'platform' && ['api_key', 'base_url'].includes(key!) || section === 'defaults' && defaultKeys.has(key!))) continue;
        const value = scalar(raw!);
        if (section === 'platform') {
            if (value !== null) result[key === 'api_key' ? 'apiKey' : 'baseUrl'] = String(value);
        } else result.defaults[key!] = key === 'multi_view_enabled' ? booleanValue(value) : value === null ? null : String(value);
    }
    return result;
}

function scalar(raw: string): string | boolean | number | null {
    if (/^[!&*[{>|]/.test(raw)) throw new Error('旧云 CLI 配置包含不支持的 YAML 结构；请使用 platform/defaults 的标量配置');
    if (raw.startsWith('"')) {
        try { return JSON.parse(raw.replace(/\s+#.*$/, '')) as string; }
        catch { throw new Error('旧云 CLI 配置的字符串格式无效'); }
    }
    if (raw.startsWith("'")) {
        const quoted = /^'((?:[^']|'')*)'\s*(?:#.*)?$/.exec(raw);
        if (!quoted) throw new Error('旧云 CLI 配置的字符串格式无效');
        return quoted[1]!.replaceAll("''", "'");
    }
    const value = raw.replace(/\s+#.*$/, '').trim();
    if (!value || /^(null|~)$/i.test(value)) return null;
    if (/^(true|false)$/i.test(value)) return value.toLowerCase() === 'true';
    return value;
}

export function booleanValue(value: unknown): boolean {
    if (typeof value === 'string') {
        if (['false', '0', 'no', 'off', ''].includes(value.toLowerCase())) return false;
        if (['true', '1', 'yes', 'on'].includes(value.toLowerCase())) return true;
    }
    return Boolean(value);
}

export function personalDefaults(input: unknown): Record<string, unknown> {
    if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('个人记忆默认配置须为对象');
    const result: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(input)) {
        if (key === 'user_id' && value === 'memos-cli') continue;
        if (!defaultKeys.has(key)) throw new Error('不支持的个人记忆默认配置项');
        if (key === 'multi_view_enabled') result[key] = booleanValue(value);
        else {
            if (value !== null && typeof value !== 'string') throw new Error('个人记忆身份配置须为字符串或 null');
            result[key] = value;
        }
    }
    return result;
}
