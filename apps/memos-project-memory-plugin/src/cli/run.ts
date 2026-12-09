import { maxBodyBytes, serviceRequest } from '../adapters/_shared/client.ts';
import { projectContext, searchCurrentTurn } from './context.ts';
import { readAddArgs, readCorrectArgs } from './add-input.ts';
import { runPersonal, hasHostIdentity, outputOptions, help, readSearchArgs } from './personal.ts';
import type { PersonalResult } from '../cloud/personal.ts';
import type { AddResult, BindResult, UnbindResult, SpacesResult, SearchResult } from '../server/service.ts';
export interface CreateResult {
    ok: boolean;
    status: 'CREATED' | 'INVALID_INPUT' | 'CONTEXT_MISSING' | 'UNAVAILABLE' | 'CREATE_UNCERTAIN' | 'BINDING_FAILED';
    data: { spaceId: string; spaceName: string; agentType: string; root: string; projectId: string; scopeId: string; uploadStartsNextTurn: true; overview: string | null } | null;
    error: { message: string; spaceId?: string } | null;
}
export type CliResult = AddResult | SearchResult | CreateResult | BindResult | UnbindResult | SpacesResult | PersonalResult;
export type Request = <T>(path: string, body: unknown, headers?: Record<string, string>) => Promise<T>;
export async function run(args: string[], request: Request = (path, body, headers) => serviceRequest(path, body, undefined, headers), env: NodeJS.ProcessEnv = process.env): Promise<CliResult> {
    try { args = outputOptions(args).args; }
    catch (error) { return { ok: false, status: 'INVALID_INPUT', data: null, error: { message: error instanceof Error ? error.message : '无效输出格式' } }; }
    if (!args.length || args.includes('--help') || args.includes('-h')) return { ok: true, status: 'HELP', data: { text: help(args) }, error: null };
    if (args[0] === 'space') {
        const options = args.slice(2);
        switch (args[1]) {
            case 'list': return listSpaces(options, request, env);
            case 'bind': return bind(options, request, env);
            case 'unbind': return unbind(options, request, env);
            case 'create': return create(options, request, env);
        }
    }
    if ((args[0] === 'add' || args[0] === 'correct') && hasHostIdentity(env)) return add(args.slice(1), request, env, args[0]);
    if (args[0] === 'search' && (hasHostIdentity(env) || args.includes('--session-id'))) return search(args.slice(1), request, env);
    return runPersonal(args, request, env);
}

async function listSpaces(args: string[], request: Request, env: NodeJS.ProcessEnv): Promise<PersonalResult> {
    const fail = (status: string, message: string): PersonalResult => ({ ok: false, status, data: null, error: { message } });
    if (args.length !== 0 && (args.length !== 2 || args[0] !== '--scope' || !['account', 'project'].includes(args[1]!)))
        return fail('INVALID_INPUT', '用法: memos space list [--scope account|project]');
    const scope = args[1] ?? 'account';
    try {
        // Host metadata selects the workspace; business input contains only scope.
        let headers: Record<string, string> | undefined;
        if (scope === 'project') {
            const identity = await projectContext(request, env);
            if ('error' in identity) return fail('CONTEXT_MISSING', identity.error);
            headers = { 'x-memos-context': identity.context };
        }
        return await request<PersonalResult>('/api/spaces/list', { scope }, headers);
    } catch { return fail('UNAVAILABLE', '空间查询暂不可用'); }
}

async function search(args: string[], request: Request, env: NodeJS.ProcessEnv): Promise<SearchResult> {
    const fail = (status: SearchResult['status'], message: string): SearchResult => ({ ok: false, status, data: null, error: { message } });
    let input: Record<string, unknown>;
    try { input = readSearchArgs(args, true); }
    catch (error) { return fail('INVALID_QUERY', error instanceof Error ? error.message : '无效检索参数'); }
    const { query, session_id, conversation_id, ...options } = input;
    try {
        return await searchCurrentTurn(request, env, query as string, session_id as string | undefined, conversation_id as string | undefined, options);
    } catch { return fail('UNAVAILABLE', '记忆检索暂不可用'); }
}

async function add(args: string[], request: Request, env: NodeJS.ProcessEnv, command: 'add' | 'correct'): Promise<AddResult> {
    const fail = (status: AddResult['status'], message: string): AddResult => ({ ok: false, status, data: null, error: { message } });
    let material: Awaited<ReturnType<typeof readAddArgs>>;
    try {
        material = await (command === 'correct' ? readCorrectArgs : readAddArgs)(args);
    } catch (error) {
        return fail('INVALID_INPUT', error instanceof Error ? error.message : '无效的记忆输入');
    }
    let identity;
    try {
        identity = await projectContext(request, env);
        if ('error' in identity) return fail('CONTEXT_MISSING', identity.error);
    } catch { return fail('UNAVAILABLE', '无法取得当前项目身份'); }
    const body = { ...identity, ...material };
    try {
        if (Buffer.byteLength(JSON.stringify(body)) > maxBodyBytes) return fail('INVALID_INPUT', '本地请求体超过 2 MiB');
    } catch { return fail('INVALID_INPUT', 'JSON 嵌套层级过深'); }
    try {
        return await request<AddResult>('/api/add', body);
    } catch { return fail('UNCERTAIN', '写入结果未确认，请核对回执，避免重复提交'); }
}

async function create(args: string[], request: Request, env: NodeJS.ProcessEnv): Promise<CreateResult> {
    const fail = (status: CreateResult['status'], message: string): CreateResult => ({ ok: false, status, data: null, error: { message } });
    const params: Record<string, string> = {};
    for (let i = 0; i < args.length; i += 2) {
        const key = args[i]!, value = args[i + 1];
        if (!['--context', '--name', '--domain'].includes(key) || value === undefined || value.startsWith('--') || params[key] !== undefined) return fail('INVALID_INPUT', '创建参数无效');
        params[key] = value;
    }
    const name = params['--name']?.trim(), domain = params['--domain']?.trim();
    if (domain && Array.from(domain).length > 24) return fail('INVALID_INPUT', '领域名称不能超过 24 个字符');
    let identity;
    try {
        identity = await projectContext(request, env, params['--context']);
        if ('error' in identity) return fail('CONTEXT_MISSING', identity.error);
    } catch { return fail('UNAVAILABLE', '无法取得当前项目身份'); }
    try {
        return await request<CreateResult>('/api/create', { ...identity, ...(name ? { name } : {}), ...(domain ? { domain } : {}) });
    } catch { return fail('CREATE_UNCERTAIN', '项目空间创建结果未确认；请核对创建结果，不要自动重试'); }
}

async function bind(args: string[], request: Request, env: NodeJS.ProcessEnv): Promise<BindResult> {
    const fail = (status: BindResult['status'], message: string): BindResult => ({ ok: false, status, data: null, error: { message } });
    if (args.length !== 2 || args[0] !== '--space-id' || !args[1]?.trim())
        return fail('INVALID_INPUT', '用法: memos space bind --space-id <Space ID>');
    try {
        const identity = await projectContext(request, env);
        if ('error' in identity) return fail('CONTEXT_MISSING', identity.error);
        const { context } = identity;
        return await request<BindResult>('/api/bind-project', { context, spaceId: args[1].trim() });
    } catch {
        return fail('UNAVAILABLE', '绑定结果未确认，请核对当前项目绑定后重试；未自动重试');
    }
}

async function unbind(args: string[], request: Request, env: NodeJS.ProcessEnv): Promise<UnbindResult> {
    const fail = (status: UnbindResult['status'], message: string): UnbindResult => ({ ok: false, status, data: null, error: { message } });
    if (args.length !== 2 || args[0] !== '--space-id' || !args[1]?.trim())
        return fail('INVALID_INPUT', '用法: memos space unbind --space-id <Space ID>');
    try {
        const identity = await projectContext(request, env);
        if ('error' in identity) return fail('CONTEXT_MISSING', identity.error);
        return await request<UnbindResult>('/api/unbind-project', { context: identity.context, spaceId: args[1].trim() });
    } catch {
        return fail('UNAVAILABLE', '解绑结果未确认，请查询当前项目绑定后核对；未自动重试');
    }
}
