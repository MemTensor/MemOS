import { routingEnvironmentKeys } from '../adapters/_shared/host-session.ts';
import { PayloadTooLarge, maxBodyBytes } from '../adapters/_shared/client.ts';
import { type AddOptions, addUsage, readAddArgs, readCorrectArgs } from './add-input.ts';
import { contextFailure, projectContext } from './context.ts';
import type { Request } from './run.ts';
import type { PersonalResult } from '../cloud/personal.ts';

type Option = { key: string; type?: 'number' | 'boolean' | 'json' | 'flag' };
const option = (key: string, type?: Option['type']): Option => ({ key, type });
const aliases: Record<string, string> = { get: 'list', origin: 'show', message: 'messages' };
const usages: Record<string, string> = {
    search: 'memos search <query> [--conversation-id <ID>] [--limit <count>]',
    add: addUsage + ' [--space-id <bound Space ID> (project) | --conversation-id <ID> (personal)]',
    list: 'memos list [--topic-id <Topic ID> --type decision|experience|timeline] [--page <page>] [--size <page size>]',
    show: 'memos show <Memory ID> [--detail brief|detail]',
    messages: 'memos messages --conversation-id <ID> [--limit <count>] [--result-ref <sha256:hash>]',
    status: 'memos status <Task ID>',
    extract: 'memos extract <text> | --message <text> | --messages <JSON array> (also accepts text from stdin)',
    feedback: 'memos feedback <feedback text>',
    delete: 'memos delete <Memory ID> | memos delete --all',
    rerank: 'memos rerank <query> <documents...> [--top-n <count>]',
    chat: 'memos chat <query> | --query <query>',
    'kb create': 'memos kb create --name <name> [--description <description>]',
    'kb remove': 'memos kb remove <KB ID>',
    'kb add-file': 'memos kb add-file --kb-id <ID> --files <JSON array>',
    'kb get-file': 'memos kb get-file --file-ids <JSON array>',
    'kb list-file': 'memos kb list-file --kb-id <ID> [--page <page>] [--page-size <count>]',
    'kb delete-file': 'memos kb delete-file --kb-id <ID> --file-ids <JSON array>',
    init: 'memos init --agent <host name>',
    uninstall: 'memos uninstall --agent <host name>',
    'config show': 'memos config show',
    'config get': 'memos config get <key>',
    'config set': 'memos config set <key> <value> [--confirm-user-id-change <token>]',
    correct: 'memos correct --memory-id <Memory ID> --input <JSON file or -> [--space-id <bound Space ID>] (append a correction message)',
    'space list': 'memos space list [--scope account|project] (default: account; project reads current-directory bindings)',
    'space show': 'memos space show <Space ID or exact name>',
    'space create': 'memos space create [--name <name>] [--domain <domain>]',
    'space bind': 'memos space bind --space-id <ID> | memos space bind --switch [<Space ID or exact name>] | memos space bind --switch --confirm <token> --to <Space ID> [--from <Space ID>] [--user-id <ID>]',
    'space unbind': 'memos space unbind --space-id <ID>',
};

export function commandName(args: string[]): string {
    return ['kb', 'config', 'space'].includes(args[0] ?? '') ? args.slice(0, 2).join(' ') : aliases[args[0] ?? ''] ?? args[0] ?? '';
}

// Keep Shell admission in sync with the public command catalog, including aliases.
export function isCliCommand(args: string[]): boolean {
    try { return Object.hasOwn(usages, commandName(outputOptions(args).args)); }
    catch { return false; }
}

export function help(args: string[] = []): string {
    const command = commandName(args.filter(arg => arg !== '--help' && arg !== '-h'));
    return (usages[command] ?? (command === 'kb' || command === 'config' || command === 'space'
        ? Object.entries(usages).filter(([key]) => key.startsWith(command + ' ')).map(([, usage]) => usage).join('\n')
        : Object.values(usages).join('\n'))) + '\nOutput options: --format json|text. The local server relays personal and project cloud requests.\n';
}

export function outputOptions(args: string[]): { args: string[]; format: 'json' | 'text' } {
    const result: string[] = [];
    let format: 'json' | 'text' | undefined;
    for (let i = 0; i < args.length; i++) {
        if (args[i] !== '--format') { result.push(args[i]!); continue; }
        const value = args[++i];
        if (format !== undefined || value !== 'json' && value !== 'text') throw new Error('--format requires json or text and may appear only once');
        format = value;
    }
    return { args: result, format: format ?? 'json' };
}

export function hasHostIdentity(env: NodeJS.ProcessEnv): boolean {
    return routingEnvironmentKeys.some(key => env[key] !== undefined);
}

function parse(args: string[], options: Record<string, Option> = {}) {
    const input: Record<string, unknown> = {}, positionals: string[] = [];
    for (let i = 0; i < args.length; i++) {
        const arg = args[i]!;
        if (!arg.startsWith('--')) { positionals.push(arg); continue; }
        const spec = options[arg];
        if (!spec || Object.hasOwn(input, spec.key)) throw new Error('Unsupported or duplicate argument: ' + arg);
        if (spec.type === 'flag') { input[spec.key] = true; continue; }
        const raw = args[++i];
        if (raw === undefined || raw.startsWith('--') || !raw.trim()) throw new Error(arg + ' requires an argument value');
        if (spec.type === 'number') {
            const n = Number(raw);
            if (!Number.isSafeInteger(n) || n <= 0) throw new Error(arg + ' must be a positive integer');
            input[spec.key] = n;
        } else if (spec.type === 'boolean') {
            if (!['true', 'false', '1', '0', 'yes', 'no', 'on', 'off'].includes(raw.toLowerCase())) throw new Error(arg + ' requires a boolean');
            input[spec.key] = ['true', '1', 'yes', 'on'].includes(raw.toLowerCase());
        } else if (spec.type === 'json') {
            try { input[spec.key] = JSON.parse(raw); } catch { throw new Error(arg + ' requires valid JSON'); }
        } else input[spec.key] = raw;
    }
    return { input, positionals };
}

function exact(positionals: string[], count: number) {
    if (positionals.length !== count || positionals.some(value => !value.trim())) throw new Error('Invalid positional argument count or content');
}
function textInput(positionals: string[], input: Record<string, unknown>, key: string) {
    if (positionals.length) { exact(positionals, 1); if (input[key] !== undefined) throw new Error('Choose either positional text or a text option'); input[key] = positionals[0]; }
    if (typeof input[key] !== 'string' || !input[key].trim()) throw new Error('Nonempty text is required');
}
function requireText(input: Record<string, unknown>, ...keys: string[]) {
    for (const key of keys) if (typeof input[key] !== 'string' || !(input[key] as string).trim()) throw new Error('Missing argument: ' + key);
}
function ids(value: unknown): boolean { return Array.isArray(value) && value.length > 0 && value.every(id => typeof id === 'string' && !!id.trim()); }
export function readSearchArgs(args: string[]): Record<string, unknown> {
    const parsed = parse(args, {
        '--query': option('query'), '--conversation-id': option('conversation_id'),
        '--limit': option('memory_limit_number', 'number'), '--memory-limit-number': option('memory_limit_number', 'number'),
        '--include-preference': option('include_preference', 'boolean'), '--preference-limit': option('preference_limit_number', 'number'),
        '--preference-limit-number': option('preference_limit_number', 'number'), '--knowledgebase-ids': option('knowledgebase_ids', 'json'),
        '--filter': option('filter', 'json'),
    });
    textInput(parsed.positionals, parsed.input, 'query');
    if (parsed.input.knowledgebase_ids !== undefined && !ids(parsed.input.knowledgebase_ids)) throw new Error('--knowledgebase-ids requires a nonempty array of strings');
    const filter = parsed.input.filter;
    if (filter !== undefined && (!filter || typeof filter !== 'object' || Array.isArray(filter))) throw new Error('--filter requires a JSON object');
    return parsed.input;
}

export function readSpaceSwitchArgs(args: string[]): Record<string, unknown> {
    const { input, positionals } = parse(args, {
        '--confirm': option('confirmationToken'), '--to': option('to'), '--from': option('from'), '--user-id': option('userId'),
    });
    if (input.confirmationToken) {
        exact(positionals, 0);
        requireText(input, 'to');
        return input;
    }
    if (Object.keys(input).length || positionals.length > 1) throw new Error('Preview with a Space name or ID before confirming a switch');
    return positionals.length ? { target: positionals[0]!.trim() } : {};
}

async function stdinText(): Promise<string> {
    if (process.stdin.isTTY) throw new Error('Extraction text is required');
    const buffers: Buffer[] = []; let size = 0;
    for await (const chunk of process.stdin) {
        const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
        size += buffer.length;
        if (size > maxBodyBytes) throw new PayloadTooLarge('Standard input');
        buffers.push(buffer);
    }
    return new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(buffers));
}

export async function runPersonal(args: string[], request: Request, env: NodeJS.ProcessEnv, addOptions: AddOptions = {}): Promise<PersonalResult> {
    const fail = (message: string, status = 'INVALID_INPUT'): PersonalResult => ({ ok: false, status, data: null, error: { message } });
    const requestedCommand = commandName(args);
    const command = requestedCommand === 'correct' ? 'add' : requestedCommand;
    const rest = args.slice(['kb', 'config', 'space'].includes(args[0] ?? '') ? 2 : 1);
    let input: Record<string, unknown>;
    let admin = false;
    try {
        const conversation = { '--conversation-id': option('conversation_id') };
        if (command === 'space list') {
            const parsed = parse(rest);
            exact(parsed.positionals, 0);
            input = {};
        } else if (command === 'search') {
            input = readSearchArgs(rest);
        } else if (command === 'chat') {
            const parsed = parse(rest, { ...conversation, '--query': option('query'), '--limit': option('memory_limit_number', 'number'),
                '--memory-limit-number': option('memory_limit_number', 'number'), '--include-preference': option('include_preference', 'boolean'),
                '--preference-limit': option('preference_limit_number', 'number'), '--preference-limit-number': option('preference_limit_number', 'number'),
                '--knowledgebase-ids': option('knowledgebase_ids', 'json') });
            input = parsed.input; textInput(parsed.positionals, input, 'query');
        } else if (command === 'add') {
            const materialArgs: string[] = []; input = {};
            for (let i = 0; i < rest.length; i++) {
                if (rest[i] !== '--conversation-id') { materialArgs.push(rest[i]!); continue; }
                const value = rest[++i];
                if (!value?.trim() || value.startsWith('--') || input.conversation_id !== undefined) throw new Error('Invalid --conversation-id argument');
                input.conversation_id = value;
            }
            const material = requestedCommand === 'correct' ? await readCorrectArgs(materialArgs) : await readAddArgs(materialArgs, addOptions);
            if (material.spaceId !== undefined) throw new Error('Selecting a Space requires valid project host identity');
            if ('text' in material) input.messages = [{ role: 'user', content: material.text }];
            else {
                const source = material.input as Record<string, unknown>;
                if (Object.keys(source).some(key => !['messages', 'conclusions'].includes(key)) || source.messages !== undefined && !Array.isArray(source.messages)
                    || source.conclusions !== undefined && (!Array.isArray(source.conclusions) || !source.conclusions.every(value => typeof value === 'string' && !!value.trim()))) throw new Error('Input requires valid messages or conclusions');
                input.messages = [...(source.messages as unknown[] ?? []), ...(source.conclusions as string[] ?? []).map(content => ({ role: 'user', content }))];
                if (!(input.messages as unknown[]).length) throw new Error('Write content must not be empty');
            }
        } else if (command === 'list') {
            const parsed = parse(rest, { '--topic-id': option('topic_id'), '--type': option('type'), '--page': option('page', 'number'), '--size': option('size', 'number'), '--include-preference': option('include_preference', 'boolean'), '--include-tool-memory': option('include_tool_memory', 'boolean') });
            exact(parsed.positionals, 0); input = parsed.input;
            if (typeof input.size === 'number' && input.size > 50) throw new Error('--size must not exceed 50');
            if ((input.topic_id === undefined) !== (input.type === undefined)) throw new Error('--topic-id and --type must be supplied together');
            if (input.type !== undefined && !['decision', 'experience', 'timeline'].includes(String(input.type))) throw new Error('--type requires decision, experience or timeline');
        } else if (command === 'show') {
            const parsed = parse(rest, { '--detail': option('detail') }); exact(parsed.positionals, 1);
            input = { memory_id: parsed.positionals[0], ...parsed.input };
            if (input.detail !== undefined && !['brief', 'detail'].includes(String(input.detail))) throw new Error('--detail requires brief or detail');
        } else if (command === 'messages') {
            const parsed = parse(rest, { ...conversation, '--result-ref': option('result_ref'), '--limit': option('message_limit_number', 'number'), '--message-limit-number': option('message_limit_number', 'number') });
            exact(parsed.positionals, 0); input = parsed.input; requireText(input, 'conversation_id');
        } else if (command === 'status') {
            const parsed = parse(rest); exact(parsed.positionals, 1); input = { task_id: parsed.positionals[0] };
        } else if (command === 'extract') {
            const parsed = parse(rest, { ...conversation, '--message': option('text'), '--messages': option('messages', 'json') }); input = parsed.input;
            if (input.messages !== undefined) { exact(parsed.positionals, 0); if (input.text !== undefined || !Array.isArray(input.messages) || !input.messages.length) throw new Error('--messages must be a nonempty array and cannot be combined with text input'); }
            else {
                if (!parsed.positionals.length && input.text === undefined) input.text = await stdinText();
                textInput(parsed.positionals, input, 'text'); input.messages = [{ role: 'user', content: input.text }]; delete input.text;
            }
        } else if (command === 'feedback') {
            const parsed = parse(rest, { ...conversation, '--feedback-content': option('feedback_content') }); input = parsed.input; textInput(parsed.positionals, input, 'feedback_content');
        } else if (command === 'delete') {
            const parsed = parse(rest, { '--all': option('all', 'flag') }); input = parsed.input;
            if (input.all) exact(parsed.positionals, 0);
            else { exact(parsed.positionals, 1); input.memory_ids = parsed.positionals; }
        } else if (command === 'rerank') {
            const parsed = parse(rest, { '--top-n': option('top_n', 'number'), '--model': option('model'), '--documents-json': option('documents', 'json') });
            input = parsed.input;
            if (input.model !== undefined && input.model !== 'memos-reranker-0.6b') throw new Error('The reranker model is fixed to memos-reranker-0.6b');
            delete input.model;
            if (parsed.positionals.length < 1) throw new Error('A query is required'); input.query = parsed.positionals[0];
            if (input.documents !== undefined) { exact(parsed.positionals, 1); if (!ids(input.documents)) throw new Error('--documents-json requires a nonempty array of strings'); }
            else { if (parsed.positionals.length < 2 || parsed.positionals.some(value => !value.trim())) throw new Error('A query and at least one nonempty document are required'); input.documents = parsed.positionals.slice(1); }
        } else if (command.startsWith('kb ')) {
            const specs: Record<string, Record<string, Option>> = {
                'kb create': { '--name': option('knowledgebase_name'), '--description': option('knowledgebase_description') },
                'kb remove': {},
                'kb add-file': { '--kb-id': option('knowledgebase_id'), '--files': option('file', 'json') },
                'kb get-file': { '--file-ids': option('file_ids', 'json') },
                'kb list-file': { '--kb-id': option('knowledgebase_id'), '--page': option('page', 'number'), '--page-size': option('page_size', 'number'), '--type': option('type') },
                'kb delete-file': { '--kb-id': option('knowledgebase_id'), '--file-ids': option('file_ids', 'json') },
            };
            if (!Object.hasOwn(specs, command)) throw new Error('Unknown knowledge-base command');
            const parsed = parse(rest, specs[command]); input = parsed.input;
            if (command === 'kb remove') { exact(parsed.positionals, 1); input.knowledgebase_id = parsed.positionals[0]; }
            else exact(parsed.positionals, 0);
            if (command === 'kb create') requireText(input, 'knowledgebase_name');
            if (['kb remove', 'kb add-file', 'kb list-file', 'kb delete-file'].includes(command)) requireText(input, 'knowledgebase_id');
            if (command === 'kb add-file') {
                if (!Array.isArray(input.file) || !input.file.length) throw new Error('--files requires a nonempty array');
                input.file = input.file.map(value => {
                    const file = typeof value === 'string' ? { content: value } : value;
                    if (!file || typeof file !== 'object' || Array.isArray(file) || typeof file.content !== 'string' || !file.content.trim() || Object.keys(file).some(key => key !== 'content')) throw new Error('Each --files entry requires a content string');
                    return file;
                });
            }
            if (['kb get-file', 'kb delete-file'].includes(command) && !ids(input.file_ids)) throw new Error('--file-ids requires a nonempty array of strings');
            if (input.type !== undefined && !['document', 'skill'].includes(String(input.type))) throw new Error('--type requires document or skill');
        } else if (command === 'init' || command === 'uninstall') {
            const parsed = parse(rest, { '--agent': option('agent') }); exact(parsed.positionals, 0); input = parsed.input; requireText(input, 'agent'); admin = true;
        } else if (['config show', 'config get', 'config set'].includes(command)) {
            const parsed = parse(rest, command === 'config set' ? { '--confirm-user-id-change': option('confirmUserIdChange') } : {});
            const count = command === 'config show' ? 0 : command === 'config get' ? 1 : 2; exact(parsed.positionals, count);
            if (parsed.input.confirmUserIdChange && parsed.positionals[0] !== 'defaults.user_id')
                throw new Error('--confirm-user-id-change requires defaults.user_id');
            input = count === 0 ? {} : count === 1 ? { key: parsed.positionals[0] } : { key: parsed.positionals[0], value: parsed.positionals[1] }; admin = true;
            Object.assign(input, parsed.input);
        } else throw new Error('Unknown command; use memos --help for supported operations');
    } catch (error) { if (error instanceof PayloadTooLarge) throw error; return fail(error instanceof Error ? error.message : 'Invalid arguments'); }
    try {
        let context: { context: string } | undefined;
        if (hasHostIdentity(env)) {
            const identity = await projectContext(request, env);
            if ('error' in identity) return contextFailure(identity);
            context = identity;
        }
        const body = { command, input, ...context };
        if (Buffer.byteLength(JSON.stringify(body)) > maxBodyBytes) throw new PayloadTooLarge();
        return await request<PersonalResult>(admin ? '/api/admin' : '/api/personal-memory',
            admin ? { command, input } : body, admin && context ? { 'x-memos-context': context.context } : undefined);
    } catch (error) { if (error instanceof PayloadTooLarge) throw error; return fail('The local service did not confirm the result; check it before retrying', ['add', 'feedback', 'delete', 'kb create', 'kb remove', 'kb add-file', 'kb delete-file'].includes(command) ? 'UNCERTAIN' : 'UNAVAILABLE'); }
}
