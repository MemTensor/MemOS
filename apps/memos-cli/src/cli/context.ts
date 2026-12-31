import { readHostSession } from '../adapters/_shared/host-session.ts';
import { engineTurn } from '../adapters/qwenwork-cn/engine.ts';
import { doubaoToolIdentity } from '../adapters/doubao-work/identity.ts';
import type { SearchResult } from '../server/service.ts';
import type { Request } from './run.ts';
import { hasHostIdentity } from './personal.ts';
import { execFile } from 'node:child_process';
import { readFile, realpath } from 'node:fs/promises';
import { basename, delimiter, join, resolve } from 'node:path';
import { promisify } from 'node:util';
import { profiles } from '../adapters/registry.ts';

/** Origin detection only denies an unbound Agent call; it never resolves a turn. */
export async function cliEnvironment(env: NodeJS.ProcessEnv = process.env): Promise<NodeJS.ProcessEnv> {
    if (hasHostIdentity(env)) return env;
    const commands = new Set(profiles.filter(profile => !['prime-agent', 'doubao-work'].includes(profile.id)).map(profile => profile.command.toLowerCase()));
    const execute = promisify(execFile);
    const blocked = () => ({ ...env, MEMOS_PM_BIND_CONTEXT: '' });
    let entries: Set<string> | undefined;
    const installedEntry = async (entry: string, flatTail?: string) => {
        if (!entries) {
            entries = new Set();
            for (const directory of (env.PATH ?? '').split(delimiter).filter(Boolean)) for (const command of commands) {
                try { entries.add(await realpath(resolve(directory, command))); } catch { /* Not on this PATH. */ }
            }
        }
        try { if (entries.has(await realpath(entry))) return true; } catch { /* ps may have split an unquoted path. */ }
        // BSD ps flattens argv. Recover only prefixes at the script position,
        // canonicalizing /tmp aliases and paths with spaces against known bins.
        if (flatTail) {
            const ends = [...flatTail.matchAll(/\s+/g)].map(match => match.index).concat(flatTail.length);
            for (const end of ends.slice(0, 32)) {
                const candidate = flatTail.slice(0, end).replace(/^(['"])([\s\S]*)\1$/, '$2');
                try { if (entries.has(await realpath(resolve(candidate)))) return true; } catch { /* Not a script path. */ }
            }
        }
        return false;
    };
    let pid = process.ppid;
    for (let depth = 0; pid > 1 && depth < 16; depth++) {
        let parent: number, args: string[], flat: string | undefined;
        try {
            if (process.platform === 'linux') {
                const [stat, line] = await Promise.all([readFile(`/proc/${pid}/stat`, 'utf8'), readFile(`/proc/${pid}/cmdline`, 'utf8')]);
                parent = Number(stat.slice(stat.lastIndexOf(')') + 1).trim().split(/\s+/)[1]);
                args = line.split('\0').filter(Boolean);
            } else if (process.platform === 'win32') {
                const { stdout } = await execute('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command',
                    `Get-CimInstance Win32_Process -Filter 'ProcessId=${pid}' | Select-Object ParentProcessId,CommandLine | ConvertTo-Json -Compress`], { timeout: 2000, maxBuffer: 65536 });
                const processInfo = JSON.parse(stdout);
                parent = Number(processInfo.ParentProcessId);
                flat = String(processInfo.CommandLine ?? ''); args = flat.match(/"[^"]*"|'[^']*'|\S+/g) ?? [];
            } else {
                const { stdout } = await execute('ps', ['-ww', '-p', String(pid), '-o', 'ppid=', '-o', 'args='], { timeout: 1000, maxBuffer: 65536 });
                const row = stdout.trim().match(/^(\d+)\s+([\s\S]+)$/);
                if (!row) return blocked();
                parent = Number(row[1]); flat = row[2]!; args = flat.match(/"[^"]*"|'[^']*'|\S+/g) ?? [];
            }
        } catch { return blocked(); }
        if (flat?.startsWith(process.execPath + ' ')) args = [process.execPath, ...(flat.slice(process.execPath.length).trim().match(/"[^"]*"|'[^']*'|\S+/g) ?? [])];
        args = args.map(arg => arg.replace(/^(['"])([\s\S]*)\1$/, '$2'));
        const executable = basename(args[0] ?? '').replace(/\.exe$/i, '').toLowerCase();
        if (commands.has(executable)) return blocked();
        if (/^(?:node(?:js)?|bun|deno)$/.test(executable)) {
            // Inspect only the executable's script, never its arbitrary business
            // arguments (which might contain an Agent name in an ordinary query).
            const script = args.slice(1).find(arg => !arg.startsWith('-'));
            const scriptAt = script && flat ? flat.indexOf(script, args[0]!.length) : -1;
            if (script && await installedEntry(resolve(script), scriptAt !== -1 ? flat?.slice(scriptAt) : undefined)) return blocked();
            return env; // A separate application is the caller, not an inferred Agent.
        }
        if (!['sh', 'bash', 'zsh', 'fish', 'dash', 'ksh', 'cmd', 'pwsh', 'powershell', 'env', 'timeout', 'sandbox-exec', 'bwrap'].includes(executable)) return env;
        if (!Number.isSafeInteger(parent) || parent <= 0 || parent === pid) return blocked();
        pid = parent;
    }
    return pid <= 1 ? env : blocked();
}

export function contextFailure(identity: { error: string; code?: string }) {
    return { ok: false, status: 'CONTEXT_MISSING', data: null, error: { message: identity.error, code: identity.code ?? 'CONTEXT_MISSING' } } as const;
}

export async function projectContext(request: Request, env: NodeJS.ProcessEnv): Promise<{ context: string } | { error: string; code?: string }> {
    const native = doubaoToolIdentity(env);
    if (native && 'error' in native) return native;
    let context = env.MEMOS_PM_BIND_CONTEXT;
    const identities = [
        ...(native ? [native] : []),
        ...(env.CODEX_THREAD_ID ? [{ agentType: 'codex-cli', nativeSessionId: env.CODEX_THREAD_ID }] : []),
        ...(env.DSH_SESSION_ID ? [{ agentType: 'deepseek-harness', nativeSessionId: env.DSH_SESSION_ID }] : []),
        ...(env.COPILOT_AGENT_SESSION_ID ? [{ agentType: 'copilot-cli', nativeSessionId: env.COPILOT_AGENT_SESSION_ID }] : []),
    ];
    if (env.MEMOS_PM_BIND_SESSION) {
        const identity = readHostSession(env.MEMOS_PM_BIND_SESSION);
        if (!identity) return { error: 'Invalid current host identity' };
        identities.push(identity);
    }
    if (env.QWEN_CODE_SESSION_ID && env.QWEN_HOME?.split(/[\\/]/).includes('.qwenworkcn')) {
        const nativeTurnId = engineTurn({session_id:env.QWEN_CODE_SESSION_ID,prompt_id:env.QWEN_CODE_PROMPT_ID,agent_id:env.QWEN_CODE_AGENT_ID});
        if (!nativeTurnId || identities.length || context !== undefined || env.RLM_SESSION_ID)
            return { error: 'Missing or conflicting Qianwen Office execution identity' };
        const result = await request<{context?: string}>('/api/bind-context', {agentType:'qwenwork-cn',nativeSessionId:env.QWEN_CODE_SESSION_ID,nativeTurnId});
        return result.context ? {context:result.context} : {error:'Qianwen Office user turn is unavailable'};
    }
    if (env.RLM_SESSION_ID) {
        if (!context && !identities.length) {
            const { primeSpaceContext } = await import('../adapters/prime-agent/skill.ts');
            const current = await primeSpaceContext(env, request);
            return current ? { context: current } : { error: 'The current host has no valid user turn' };
        }
        identities.push({ agentType: 'prime-agent', nativeSessionId: env.RLM_SESSION_ID });
    }
    const unique = [...new Map(identities.map(identity => [JSON.stringify([identity.agentType, identity.nativeSessionId]), identity])).values()];
    const originAgent = env.QWEN_CODE_CLI ? 'qwen-code' : undefined;
    if (unique.length > 1 || originAgent && unique.some(identity => identity.agentType !== originAgent))
        return { error: 'This tool execution contains conflicting host identities', code: 'CONTEXT_MISMATCH' };
    if (!context && native) {
        context = (await request<{context?: string}>('/api/bind-context', native)).context;
    }
    if (!context) return { error: 'This tool call lacks valid user-turn context; use the host-provided MemOS tool' };
    const verified = await request<{context?: string; code?: string}>('/api/bind-context', { ...unique[0], ...(originAgent ? { agentType: originAgent } : {}), context });
    if (verified.context !== context) return { error: 'Tool execution context mismatches host identity or has expired', code: verified.code ?? 'CONTEXT_MISMATCH' };
    return { context };
}

export async function searchCurrentTurn(request: Request, env: NodeJS.ProcessEnv, query: string, options: Record<string, unknown> = {}): Promise<SearchResult> {
    const extra = Object.keys(options).length ? { options } : {};
    if (env.RLM_SESSION_ID) {
        const { searchPrimeMemory } = await import('../adapters/prime-agent/skill.ts');
        return searchPrimeMemory(query, env, (path, body) => request(path, path === '/api/search' ? { ...(body as Record<string, unknown>), ...extra } : body));
    }
    const identity = await projectContext(request, env);
    if ('error' in identity) return contextFailure(identity);
    return request<SearchResult>('/api/search', { ...identity, query, ...extra });
}
