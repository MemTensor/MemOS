import type { ErrorDetail } from '../cloud/errors.ts';
import { PayloadTooLarge, maxBodyBytes, serviceRequest } from '../adapters/_shared/client.ts';
import { contextFailure, projectContext, searchCurrentTurn } from './context.ts';
import { type AddOptions, readAddArgs, readCorrectArgs } from './add-input.ts';
import { runPersonal, hasHostIdentity, outputOptions, help, readSearchArgs, readSpaceSwitchArgs } from './personal.ts';
import type { PersonalResult } from '../cloud/personal.ts';
import type { AddResult, BindResult, UnbindResult, SpacesResult, SearchResult } from '../server/service.ts';
export interface CreateResult {
    ok: boolean;
    status: 'CREATED' | 'INVALID_INPUT' | 'CONTEXT_MISSING' | 'UNAVAILABLE' | 'CREATE_UNCERTAIN' | 'BINDING_FAILED';
    data: { spaceId: string; spaceName: string; agentType: string; root: string; projectId: string; scopeId: string; uploadStartsNextTurn: boolean; overview: string | null } | null;
    error: { message: string; spaceId?: string } | null;
}
export type CliResult = (AddResult | SearchResult | CreateResult | BindResult | UnbindResult | SpacesResult | PersonalResult)
    & { error: ErrorDetail | null };
export type Request = <T>(path: string, body: unknown, headers?: Record<string, string>) => Promise<T>;
export async function run(args: string[], request: Request = (path, body, headers) => serviceRequest(path, body, undefined, headers), env: NodeJS.ProcessEnv = process.env, addOptions: AddOptions = {}): Promise<CliResult> {
    try { return await dispatch(args, request, env, addOptions); }
    catch (error) {
        if (!(error instanceof PayloadTooLarge)) throw error;
        return {ok:false,status:error.code,data:null,error:{message:error.message,code:error.code}};
    }
}
async function dispatch(args: string[], request: Request, env: NodeJS.ProcessEnv, addOptions: AddOptions): Promise<CliResult> {
    try { args = outputOptions(args).args; }
    catch (error) { return { ok: false, status: 'INVALID_INPUT', data: null, error: { message: error instanceof Error ? error.message : 'Invalid output format' } }; }
    if (!args.length || args.includes('--help') || args.includes('-h')) return { ok: true, status: 'HELP', data: { text: help(args) }, error: null };
    if (args[0] === 'space') {
        const options = args.slice(2);
        switch (args[1]) {
            case 'list': return listSpaces(options, request, env);
            case 'show': return showSpace(options, request, env);
            case 'bind': return options[0] === '--switch' ? switchSpace(options.slice(1), request, env) : bind(options, request, env);
            case 'unbind': return unbind(options, request, env);
            case 'create': return create(options, request, env);
        }
    }
    if ((args[0] === 'add' || args[0] === 'correct') && hasHostIdentity(env)) return add(args.slice(1), request, env, args[0], addOptions);
    if (args[0] === 'search' && hasHostIdentity(env)) return search(args.slice(1), request, env);
    return runPersonal(args, request, env, addOptions);
}

async function listSpaces(args: string[], request: Request, env: NodeJS.ProcessEnv): Promise<PersonalResult> {
    const fail = (status: string, message: string): PersonalResult => ({ ok: false, status, data: null, error: { message } });
    if (args.length !== 0 && (args.length !== 2 || args[0] !== '--scope' || !['account', 'project'].includes(args[1]!)))
        return fail('INVALID_INPUT', 'Usage: memos space list [--scope account|project]');
    const scope = args[1] ?? 'account';
    try {
        // Host metadata selects the workspace; business input contains only scope.
        let headers: Record<string, string> | undefined;
        if (scope === 'project' || hasHostIdentity(env)) {
            const identity = await projectContext(request, env);
            if ('error' in identity) return contextFailure(identity);
            headers = { 'x-memos-context': identity.context };
        }
        return await request<PersonalResult>('/api/spaces/list', { scope }, headers);
    } catch (error) { if (error instanceof PayloadTooLarge) throw error; return fail('UNAVAILABLE', 'Space listing is unavailable'); }
}

async function showSpace(args: string[], request: Request, env: NodeJS.ProcessEnv): Promise<PersonalResult> {
    const target = args[0]?.trim();
    if (args.length !== 1 || !target || target.startsWith('--'))
        return { ok: false, status: 'INVALID_INPUT', data: null, error: { message: 'Usage: memos space show <Space ID or exact name>' } };
    try {
        let headers: Record<string, string> | undefined;
        if (hasHostIdentity(env)) {
            const identity = await projectContext(request, env);
            if ('error' in identity) return contextFailure(identity);
            headers = { 'x-memos-context': identity.context };
        }
        return await request<PersonalResult>('/api/spaces/show', { target }, headers);
    } catch (error) {
        if (error instanceof PayloadTooLarge) throw error;
        return { ok: false, status: 'UNAVAILABLE', data: null, error: { message: 'Space overview is unavailable' } };
    }
}

async function switchSpace(args: string[], request: Request, env: NodeJS.ProcessEnv): Promise<PersonalResult> {
    let input: Record<string, unknown>;
    try { input = readSpaceSwitchArgs(args); }
    catch (error) {
        return { ok: false, status: 'INVALID_INPUT', data: null, error: { message: error instanceof Error ? error.message : 'Invalid switch arguments' } };
    }
    try {
        const identity = await projectContext(request, env);
        if ('error' in identity) return contextFailure(identity);
        return await request<PersonalResult>('/api/spaces/switch', input, { 'x-memos-context': identity.context });
    } catch (error) {
        if (error instanceof PayloadTooLarge) throw error;
        return { ok: false, status: 'UNAVAILABLE', data: null, error: { message: input.confirmationToken
            ? 'Switch outcome is unconfirmed. Check the current project bindings before retrying.'
            : 'The Space switch preview is unavailable.' } };
    }
}

async function search(args: string[], request: Request, env: NodeJS.ProcessEnv): Promise<SearchResult> {
    const fail = (status: SearchResult['status'], message: string): SearchResult => ({ ok: false, status, data: null, error: { message } });
    let input: Record<string, unknown>;
    try { input = readSearchArgs(args); }
    catch (error) { return fail('INVALID_QUERY', error instanceof Error ? error.message : 'Invalid search arguments'); }
    if ('conversation_id' in input) return fail('INVALID_QUERY', 'The host supplies the current session and turn; pass only business arguments');
    const { query, ...options } = input;
    try {
        return await searchCurrentTurn(request, env, query as string, options);
    } catch (error) { if (error instanceof PayloadTooLarge) throw error; return fail('UNAVAILABLE', 'Memory retrieval is unavailable'); }
}

async function add(args: string[], request: Request, env: NodeJS.ProcessEnv, command: 'add' | 'correct', addOptions: AddOptions): Promise<AddResult> {
    const fail = (status: AddResult['status'], message: string): AddResult => ({ ok: false, status, data: null, error: { message } });
    let material: Awaited<ReturnType<typeof readAddArgs>>;
    try {
        material = command === 'correct' ? await readCorrectArgs(args) : await readAddArgs(args, addOptions);
    } catch (error) {
        if (error instanceof PayloadTooLarge) throw error;
        return fail('INVALID_INPUT', error instanceof Error ? error.message : 'Invalid memory input');
    }
    let identity;
    try {
        identity = await projectContext(request, env);
        if ('error' in identity) return contextFailure(identity);
    } catch (error) { if (error instanceof PayloadTooLarge) throw error; return fail('UNAVAILABLE', 'Cannot resolve current project identity'); }
    const body = { ...identity, ...material };
    try {
        if (Buffer.byteLength(JSON.stringify(body)) > maxBodyBytes) throw new PayloadTooLarge();
    } catch (error) { if (error instanceof PayloadTooLarge) throw error; return fail('INVALID_INPUT', 'JSON nesting is too deep'); }
    try {
        return await request<AddResult>('/api/add', body);
    } catch (error) { if (error instanceof PayloadTooLarge) throw error; return fail('UNCERTAIN', 'Write outcome is unconfirmed; check receipts to avoid duplicate submissions'); }
}

async function create(args: string[], request: Request, env: NodeJS.ProcessEnv): Promise<CreateResult> {
    const fail = (status: CreateResult['status'], message: string): CreateResult => ({ ok: false, status, data: null, error: { message } });
    const params: Record<string, string> = {};
    for (let i = 0; i < args.length; i += 2) {
        const key = args[i]!, value = args[i + 1];
        if (!['--name', '--domain'].includes(key) || value === undefined || value.startsWith('--') || params[key] !== undefined) return fail('INVALID_INPUT', 'Invalid creation arguments');
        params[key] = value;
    }
    const name = params['--name']?.trim(), domain = params['--domain']?.trim();
    if (domain && Array.from(domain).length > 24) return fail('INVALID_INPUT', 'Domain must not exceed 24 characters');
    let identity;
    try {
        identity = await projectContext(request, env);
        if ('error' in identity) return contextFailure(identity);
    } catch (error) { if (error instanceof PayloadTooLarge) throw error; return fail('UNAVAILABLE', 'Cannot resolve current project identity'); }
    try {
        return await request<CreateResult>('/api/create', { ...identity, ...(name ? { name } : {}), ...(domain ? { domain } : {}) });
    } catch (error) { if (error instanceof PayloadTooLarge) throw error; return fail('CREATE_UNCERTAIN', 'Space creation is unconfirmed. Check your account for duplicates. You can retry or bind an existing Space.'); }
}

async function bind(args: string[], request: Request, env: NodeJS.ProcessEnv): Promise<BindResult> {
    const fail = (status: BindResult['status'], message: string): BindResult => ({ ok: false, status, data: null, error: { message } });
    if (args.length !== 2 || args[0] !== '--space-id' || !args[1]?.trim())
        return fail('INVALID_INPUT', 'Usage: memos space bind --space-id <Space ID>');
    try {
        const identity = await projectContext(request, env);
        if ('error' in identity) return contextFailure(identity);
        const { context } = identity;
        return await request<BindResult>('/api/bind-project', { context, spaceId: args[1].trim() });
    } catch (error) {
        if (error instanceof PayloadTooLarge) throw error;
        return fail('UNAVAILABLE', 'Binding outcome is unconfirmed; check current project bindings before retrying; no automatic retry was made');
    }
}

async function unbind(args: string[], request: Request, env: NodeJS.ProcessEnv): Promise<UnbindResult> {
    const fail = (status: UnbindResult['status'], message: string): UnbindResult => ({ ok: false, status, data: null, error: { message } });
    if (args.length !== 2 || args[0] !== '--space-id' || !args[1]?.trim())
        return fail('INVALID_INPUT', 'Usage: memos space unbind --space-id <Space ID>');
    try {
        const identity = await projectContext(request, env);
        if ('error' in identity) return contextFailure(identity);
        return await request<UnbindResult>('/api/unbind-project', { context: identity.context, spaceId: args[1].trim() });
    } catch (error) {
        if (error instanceof PayloadTooLarge) throw error;
        return fail('UNAVAILABLE', 'Unbinding outcome is unconfirmed; check current project bindings; no automatic retry was made');
    }
}
