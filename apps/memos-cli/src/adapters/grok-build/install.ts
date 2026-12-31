import { execFile } from 'node:child_process';
import { homedir } from 'node:os';
import { isAbsolute, join, resolve } from 'node:path';
import { promisify, isDeepStrictEqual } from 'node:util';
import { object } from '../_shared/transcript.ts';
import { installPath, readText, type InstallPlan } from '../_shared/install-files.ts';

const run = promisify(execFile);

export function grokHome(home = homedir()) {
    // Never leak a process override into another user's installation.
    const override = home === homedir() && process.env.GROK_HOME;
    if (!override) return join(home, '.grok');
    if (!isAbsolute(override)) throw new Error('GROK_HOME must be an absolute path.');
    return resolve(override);
}

/** Retire only recorded hooks, in the same transaction as the new installation. */
export async function moveGrokHooks(previous: Record<string, unknown>, path: string, configs: InstallPlan['configs']) {
    const old = previous.configPath;
    if (typeof old !== 'string' || await installPath(old) === await installPath(path)) return;
    const before = await readText(old);
    if (!before?.trim()) return;
    const config = JSON.parse(before);
    const hooks = object(config.hooks);
    let changed = false;
    for (const [event, entry] of Object.entries(object(previous.entries))) {
        const list = hooks[event];
        if (!Array.isArray(list)) continue;
        const retained = list.filter(item => !isDeepStrictEqual(item, entry));
        if (retained.length === list.length) continue;
        changed = true;
        if (retained.length) hooks[event] = retained;
        else delete hooks[event];
    }
    if (changed) configs.push({ path: old, before, text: JSON.stringify(config, null, 2) + '\n' });
}

export type GrokRoute = 'verified' | 'conflict' | 'unverified';

/** Ask the host which server it selected. Do not start tools or log unrelated MCP entries. */
export async function checkGrokRoute(command: string | undefined, home: string, executable: string, entry: string): Promise<GrokRoute> {
    if (!command) return 'unverified';
    try {
        const { stdout } = await run(command, ['mcp', 'list', '--json'], {
            cwd: home, env: { ...process.env, HOME: home, GROK_HOME: grokHome(home) },
            timeout: 3000, maxBuffer: 1024 * 1024,
        });
        const servers: unknown = JSON.parse(stdout);
        if (!Array.isArray(servers)) return 'unverified';
        const matches = servers.map(object).filter(server => server.name === 'memos');
        const server = matches[0];
        return matches.length === 1 && server && server.enabled !== false &&
            server.command === executable && isDeepStrictEqual(server.args, [entry, '--agent', 'grok-build'])
            ? 'verified' : 'conflict';
    } catch { return 'unverified'; }
}

export const grokWarnings = {
    conflict: 'Grok MCP: The active memos server is missing, disabled or points to another command. Check GROK_HOME and grok mcp list --json. Repair Grok Build and restart the host. Keep any separate legacy Cursor configuration.',
    unverified: 'Grok MCP: Cannot verify the active memos server. Check GROK_HOME and grok mcp list --json for --agent grok-build before restarting the host.',
};
