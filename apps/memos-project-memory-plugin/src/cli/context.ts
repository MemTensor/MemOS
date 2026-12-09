import { doubaoToolIdentity } from '../adapters/doubao-work/identity.ts';
import type { SearchResult } from '../server/service.ts';
import type { Request } from './run.ts';

export async function projectContext(request: Request, env: NodeJS.ProcessEnv, suppliedContext?: string): Promise<{ context: string } | { error: string }> {
    const native = doubaoToolIdentity(env);
    if (native && 'error' in native) return native;
    if (suppliedContext !== undefined) {
        if (!suppliedContext.trim()) return { error: '缺少宿主提供的当前创建上下文' };
        if (!native) return { context: suppliedContext };
    }
    let context = suppliedContext ?? env.MEMOS_PM_BIND_CONTEXT;
    const identities = [
        ...(native ? [native] : []),
        ...(env.CODEX_THREAD_ID ? [{ agentType: 'codex-cli', nativeSessionId: env.CODEX_THREAD_ID }] : []),
        ...(env.DSH_SESSION_ID ? [{ agentType: 'deepseek-harness', nativeSessionId: env.DSH_SESSION_ID }] : []),
        ...(env.COPILOT_AGENT_SESSION_ID ? [{ agentType: 'copilot-cli', nativeSessionId: env.COPILOT_AGENT_SESSION_ID }] : []),
    ];
    if (env.MEMOS_PM_BIND_SESSION) {
        let identity: unknown;
        try { identity = JSON.parse(env.MEMOS_PM_BIND_SESSION); } catch { return { error: '当前宿主身份无效' }; }
        if (!identity || typeof identity !== 'object' || Array.isArray(identity)
            || Object.keys(identity).sort().join(',') !== 'agentType,nativeSessionId'
            || typeof (identity as Record<string, unknown>).agentType !== 'string'
            || typeof (identity as Record<string, unknown>).nativeSessionId !== 'string')
            return { error: '当前宿主身份无效' };
        identities.push(identity as {agentType: string; nativeSessionId: string});
    }
    if (env.RLM_SESSION_ID) {
        if (!context && !identities.length) {
            const { primeSpaceContext } = await import('../adapters/prime-agent/skill.ts');
            const current = await primeSpaceContext(env, request);
            return current ? { context: current } : { error: '当前宿主没有有效用户轮' };
        }
        identities.push({ agentType: 'prime-agent', nativeSessionId: env.RLM_SESSION_ID });
    }
    const unique = [...new Map(identities.map(identity => [JSON.stringify([identity.agentType, identity.nativeSessionId]), identity])).values()];
    if (unique.length > 1 || !context && !unique.length)
        return { error: '缺少唯一的当前宿主身份，请使用宿主交付的本轮项目空间入口' };
    if (unique.length) {
        const current = (await request<{context?: string}>('/api/bind-context', unique[0])).context;
        if (context && current !== context)
            return { error: '继承的绑定环境与当前宿主身份不一致，请使用本轮项目空间入口' };
        context = current;
    }
    if (!context) return { error: '当前会话没有有效用户轮，请使用本轮项目空间入口' };
    return { context };
}

export async function searchCurrentTurn(request: Request, env: NodeJS.ProcessEnv, query: string, sessionId?: string, conversationId?: string, options: Record<string, unknown> = {}): Promise<SearchResult> {
    const fail = (status: SearchResult['status'], message: string): SearchResult => ({ ok: false, status, data: null, error: { message } });
    const extra = Object.keys(options).length ? { options } : {};
    const explicit = sessionId !== undefined || conversationId !== undefined;
    if (!explicit) {
        sessionId = env.MEMOS_PM_SESSION_ID;
        conversationId = env.MEMOS_PM_CONVERSATION_ID;
    }
    if (explicit || sessionId || conversationId || env.RLM_SESSION_ID) {
        // Legacy search identities cannot override a host that supplies its own turn.
        const native = doubaoToolIdentity(env);
        if (native && 'error' in native) return fail('CONTEXT_MISSING', native.error);
        if (explicit && (native || env.RLM_SESSION_ID)) return fail('INVALID_QUERY', '此宿主自行提供检索身份，只需传入问题');
        if (env.RLM_SESSION_ID) {
            const { searchPrimeMemory } = await import('../adapters/prime-agent/skill.ts');
            return searchPrimeMemory(query, env, (path, body) => request(path, path === '/api/search' ? { ...(body as Record<string, unknown>), ...extra } : body));
        }
        if (!sessionId || !conversationId) return fail('CONTEXT_MISSING', '缺少当前会话或轮次标识');
        return request<SearchResult>('/api/search', { sessionId, conversationId, query, ...extra });
    }
    const identity = await projectContext(request, env);
    if ('error' in identity) return fail('CONTEXT_MISSING', identity.error);
    return request<SearchResult>('/api/search', { ...identity, query, ...extra });
}
