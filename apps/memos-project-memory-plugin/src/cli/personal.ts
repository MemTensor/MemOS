import { maxBodyBytes } from '../adapters/_shared/client.ts';
import { readAddArgs, readCorrectArgs } from './add-input.ts';
import { projectContext } from './context.ts';
import type { Request } from './run.ts';
import type { PersonalResult } from '../cloud/personal.ts';

type Option = { key: string; type?: 'number' | 'boolean' | 'json' | 'flag' };
const option = (key: string, type?: Option['type']): Option => ({ key, type });
const aliases: Record<string, string> = { get: 'list', origin: 'show', message: 'messages' };
const usages: Record<string, string> = {
    search: 'memos search <问题> [--conversation-id <ID>] [--limit <数量>]',
    add: 'memos add <正文> | memos add --input <JSON文件或 -> [--conversation-id <ID>]',
    list: 'memos list [--page <页码>] [--size <每页数量>]',
    show: 'memos show <Memory ID> [--detail brief|detail]',
    messages: 'memos messages --conversation-id <ID> [--limit <数量>]',
    status: 'memos status <Task ID>',
    extract: 'memos extract <文本> | --message <文本> | --messages <JSON数组>（也可从标准输入读取文本）',
    feedback: 'memos feedback <反馈文本>',
    delete: 'memos delete <Memory ID> | memos delete --all',
    rerank: 'memos rerank <问题> <文档...> [--top-n <数量>]',
    chat: 'memos chat <问题> | --query <问题>',
    'kb create': 'memos kb create --name <名称> [--description <描述>]',
    'kb remove': 'memos kb remove <KB ID>',
    'kb add-file': 'memos kb add-file --kb-id <ID> --files <JSON数组>',
    'kb get-file': 'memos kb get-file --file-ids <JSON数组>',
    'kb list-file': 'memos kb list-file --kb-id <ID> [--page <页码>] [--page-size <数量>]',
    'kb delete-file': 'memos kb delete-file --kb-id <ID> --file-ids <JSON数组>',
    init: 'memos init --agent <宿主名称>',
    uninstall: 'memos uninstall --agent <宿主名称>',
    'config show': 'memos config show',
    'config get': 'memos config get <配置项>',
    'config set': 'memos config set <配置项> <值>',
    correct: 'memos correct --memory-id <Memory ID> --input <JSON文件或 -> [--space-id <已绑定的 Space ID>]（追加修订消息）',
    'space list': 'memos space list [--scope account|project]（默认 account；project 查询当前目录绑定）',
    'space create': 'memos space create [--name <名称>] [--domain <领域>]',
    'space bind': 'memos space bind --space-id <ID>',
    'space unbind': 'memos space unbind --space-id <ID>',
};

export function commandName(args: string[]): string {
    return ['kb', 'config', 'space'].includes(args[0] ?? '') ? args.slice(0, 2).join(' ') : aliases[args[0] ?? ''] ?? args[0] ?? '';
}

export function help(args: string[] = []): string {
    const command = commandName(args.filter(arg => arg !== '--help' && arg !== '-h'));
    return (usages[command] ?? (command === 'kb' || command === 'config' || command === 'space'
        ? Object.entries(usages).filter(([key]) => key.startsWith(command + ' ')).map(([, usage]) => usage).join('\n')
        : Object.values(usages).join('\n'))) + '\n输出选项：--format json|text。个人与项目云请求均由本地 server 中转。\n';
}

export function outputOptions(args: string[]): { args: string[]; format: 'json' | 'text' } {
    const result: string[] = [];
    let format: 'json' | 'text' | undefined;
    for (let i = 0; i < args.length; i++) {
        if (args[i] !== '--format') { result.push(args[i]!); continue; }
        const value = args[++i];
        if (format !== undefined || value !== 'json' && value !== 'text') throw new Error('--format 需要指定 json 或 text，且只能出现一次');
        format = value;
    }
    return { args: result, format: format ?? 'json' };
}

export function hasHostIdentity(env: NodeJS.ProcessEnv): boolean {
    return ['MCP_VM_CONVERSATION_ID', 'DOUBAO_OFFICE_ANSWER_MESSAGE_ID', 'CODEX_THREAD_ID', 'DSH_SESSION_ID',
        'COPILOT_AGENT_SESSION_ID', 'RLM_SESSION_ID', 'MEMOS_PM_BIND_SESSION', 'MEMOS_PM_BIND_CONTEXT',
        'MEMOS_PM_SESSION_ID', 'MEMOS_PM_CONVERSATION_ID'].some(key => env[key] !== undefined);
}

function parse(args: string[], options: Record<string, Option> = {}) {
    const input: Record<string, unknown> = {}, positionals: string[] = [];
    for (let i = 0; i < args.length; i++) {
        const arg = args[i]!;
        if (!arg.startsWith('--')) { positionals.push(arg); continue; }
        const spec = options[arg];
        if (!spec || Object.hasOwn(input, spec.key)) throw new Error('不支持或重复的参数：' + arg);
        if (spec.type === 'flag') { input[spec.key] = true; continue; }
        const raw = args[++i];
        if (raw === undefined || raw.startsWith('--') || !raw.trim()) throw new Error(arg + ' 缺少参数值');
        if (spec.type === 'number') {
            const n = Number(raw);
            if (!Number.isSafeInteger(n) || n <= 0) throw new Error(arg + ' 必须为正整数');
            input[spec.key] = n;
        } else if (spec.type === 'boolean') {
            if (!['true', 'false', '1', '0', 'yes', 'no', 'on', 'off'].includes(raw.toLowerCase())) throw new Error(arg + ' 需要布尔值');
            input[spec.key] = ['true', '1', 'yes', 'on'].includes(raw.toLowerCase());
        } else if (spec.type === 'json') {
            try { input[spec.key] = JSON.parse(raw); } catch { throw new Error(arg + ' 需要有效 JSON'); }
        } else input[spec.key] = raw;
    }
    return { input, positionals };
}

function exact(positionals: string[], count: number) {
    if (positionals.length !== count || positionals.some(value => !value.trim())) throw new Error('位置参数数量或内容无效');
}
function textInput(positionals: string[], input: Record<string, unknown>, key: string) {
    if (positionals.length) { exact(positionals, 1); if (input[key] !== undefined) throw new Error('文本位置参数与选项只能使用一种'); input[key] = positionals[0]; }
    if (typeof input[key] !== 'string' || !input[key].trim()) throw new Error('缺少非空文本');
}
function requireText(input: Record<string, unknown>, ...keys: string[]) {
    for (const key of keys) if (typeof input[key] !== 'string' || !(input[key] as string).trim()) throw new Error('缺少参数：' + key);
}
function ids(value: unknown): boolean { return Array.isArray(value) && value.length > 0 && value.every(id => typeof id === 'string' && !!id.trim()); }
export function readSearchArgs(args: string[], projectIdentity = false): Record<string, unknown> {
    const parsed = parse(args, {
        '--query': option('query'), '--conversation-id': option('conversation_id'),
        '--limit': option('memory_limit_number', 'number'), '--memory-limit-number': option('memory_limit_number', 'number'),
        '--include-preference': option('include_preference', 'boolean'), '--preference-limit': option('preference_limit_number', 'number'),
        '--preference-limit-number': option('preference_limit_number', 'number'), '--knowledgebase-ids': option('knowledgebase_ids', 'json'),
        '--filter': option('filter', 'json'), ...(projectIdentity ? { '--session-id': option('session_id') } : {}),
    });
    textInput(parsed.positionals, parsed.input, 'query');
    if (parsed.input.knowledgebase_ids !== undefined && !ids(parsed.input.knowledgebase_ids)) throw new Error('--knowledgebase-ids 需要非空字符串数组');
    const filter = parsed.input.filter;
    if (filter !== undefined && (!filter || typeof filter !== 'object' || Array.isArray(filter))) throw new Error('--filter 需要 JSON 对象');
    return parsed.input;
}

async function stdinText(): Promise<string> {
    if (process.stdin.isTTY) throw new Error('缺少提取文本');
    const buffers: Buffer[] = []; let size = 0;
    for await (const chunk of process.stdin) {
        const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
        size += buffer.length;
        if (size > maxBodyBytes) throw new Error('标准输入超过 2 MiB');
        buffers.push(buffer);
    }
    return new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(buffers));
}

export async function runPersonal(args: string[], request: Request, env: NodeJS.ProcessEnv): Promise<PersonalResult> {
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
                if (!value?.trim() || value.startsWith('--') || input.conversation_id !== undefined) throw new Error('--conversation-id 参数无效');
                input.conversation_id = value;
            }
            const material = await (requestedCommand === 'correct' ? readCorrectArgs : readAddArgs)(materialArgs);
            if (material.spaceId !== undefined) throw new Error('指定 Space 需要有效的项目宿主身份');
            if ('text' in material) input.messages = [{ role: 'user', content: material.text }];
            else {
                const source = material.input as Record<string, unknown>;
                if (Object.keys(source).some(key => !['messages', 'conclusions'].includes(key)) || source.messages !== undefined && !Array.isArray(source.messages)
                    || source.conclusions !== undefined && (!Array.isArray(source.conclusions) || !source.conclusions.every(value => typeof value === 'string' && !!value.trim()))) throw new Error('输入需要有效 messages 或 conclusions');
                input.messages = [...(source.messages as unknown[] ?? []), ...(source.conclusions as string[] ?? []).map(content => ({ role: 'user', content }))];
                if (!(input.messages as unknown[]).length) throw new Error('写入内容不能为空');
            }
        } else if (command === 'list') {
            if (rest.includes('--topic-id') || rest.includes('--type')) throw new Error('项目主题内条目查询暂未接入，本期仅支持个人记忆分页');
            const parsed = parse(rest, { '--page': option('page', 'number'), '--size': option('size', 'number'), '--include-preference': option('include_preference', 'boolean'), '--include-tool-memory': option('include_tool_memory', 'boolean') });
            exact(parsed.positionals, 0); input = parsed.input;
            if (typeof input.size === 'number' && input.size > 50) throw new Error('--size 不能超过 50');
        } else if (command === 'show') {
            const parsed = parse(rest, { '--detail': option('detail') }); exact(parsed.positionals, 1);
            input = { memory_id: parsed.positionals[0], ...parsed.input };
            if (input.detail !== undefined && !['brief', 'detail'].includes(String(input.detail))) throw new Error('--detail 需要 brief 或 detail');
        } else if (command === 'messages') {
            const parsed = parse(rest, { ...conversation, '--limit': option('message_limit_number', 'number'), '--message-limit-number': option('message_limit_number', 'number') });
            exact(parsed.positionals, 0); input = parsed.input; requireText(input, 'conversation_id');
        } else if (command === 'status') {
            const parsed = parse(rest); exact(parsed.positionals, 1); input = { task_id: parsed.positionals[0] };
        } else if (command === 'extract') {
            const parsed = parse(rest, { ...conversation, '--message': option('text'), '--messages': option('messages', 'json') }); input = parsed.input;
            if (input.messages !== undefined) { exact(parsed.positionals, 0); if (input.text !== undefined || !Array.isArray(input.messages) || !input.messages.length) throw new Error('--messages 与文本输入不能混用，且必须为非空数组'); }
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
            if (input.model !== undefined && input.model !== 'memos-reranker-0.6b') throw new Error('重排模型固定为 memos-reranker-0.6b');
            delete input.model;
            if (parsed.positionals.length < 1) throw new Error('缺少问题'); input.query = parsed.positionals[0];
            if (input.documents !== undefined) { exact(parsed.positionals, 1); if (!ids(input.documents)) throw new Error('--documents-json 需要非空字符串数组'); }
            else { if (parsed.positionals.length < 2 || parsed.positionals.some(value => !value.trim())) throw new Error('需要问题和至少一篇非空文档'); input.documents = parsed.positionals.slice(1); }
        } else if (command.startsWith('kb ')) {
            const specs: Record<string, Record<string, Option>> = {
                'kb create': { '--name': option('knowledgebase_name'), '--description': option('knowledgebase_description') },
                'kb remove': {},
                'kb add-file': { '--kb-id': option('knowledgebase_id'), '--files': option('file', 'json') },
                'kb get-file': { '--file-ids': option('file_ids', 'json') },
                'kb list-file': { '--kb-id': option('knowledgebase_id'), '--page': option('page', 'number'), '--page-size': option('page_size', 'number'), '--type': option('type') },
                'kb delete-file': { '--kb-id': option('knowledgebase_id'), '--file-ids': option('file_ids', 'json') },
            };
            if (!Object.hasOwn(specs, command)) throw new Error('未知知识库命令');
            const parsed = parse(rest, specs[command]); input = parsed.input;
            if (command === 'kb remove') { exact(parsed.positionals, 1); input.knowledgebase_id = parsed.positionals[0]; }
            else exact(parsed.positionals, 0);
            if (command === 'kb create') requireText(input, 'knowledgebase_name');
            if (['kb remove', 'kb add-file', 'kb list-file', 'kb delete-file'].includes(command)) requireText(input, 'knowledgebase_id');
            if (command === 'kb add-file') {
                if (!Array.isArray(input.file) || !input.file.length) throw new Error('--files 需要非空数组');
                input.file = input.file.map(value => {
                    const file = typeof value === 'string' ? { content: value } : value;
                    if (!file || typeof file !== 'object' || Array.isArray(file) || typeof file.content !== 'string' || !file.content.trim() || Object.keys(file).some(key => key !== 'content')) throw new Error('--files 条目需要 content 字符串');
                    return file;
                });
            }
            if (['kb get-file', 'kb delete-file'].includes(command) && !ids(input.file_ids)) throw new Error('--file-ids 需要非空字符串数组');
            if (input.type !== undefined && !['document', 'skill'].includes(String(input.type))) throw new Error('--type 需要 document 或 skill');
        } else if (command === 'init' || command === 'uninstall') {
            const parsed = parse(rest, { '--agent': option('agent') }); exact(parsed.positionals, 0); input = parsed.input; requireText(input, 'agent'); admin = true;
        } else if (['config show', 'config get', 'config set'].includes(command)) {
            const parsed = parse(rest); const count = command === 'config show' ? 0 : command === 'config get' ? 1 : 2; exact(parsed.positionals, count);
            input = count === 0 ? {} : count === 1 ? { key: parsed.positionals[0] } : { key: parsed.positionals[0], value: parsed.positionals[1] }; admin = true;
        } else throw new Error('未知命令；使用 memos --help 查看支持的操作');
    } catch (error) { return fail(error instanceof Error ? error.message : '无效参数'); }
    try {
        let context: { context: string } | undefined;
        if (['list', 'chat', 'extract', 'feedback'].includes(command) && hasHostIdentity(env)) {
            const identity = await projectContext(request, env);
            if ('error' in identity) return fail(identity.error, 'CONTEXT_MISSING');
            context = identity;
        }
        const body = { command, input, ...context };
        if (Buffer.byteLength(JSON.stringify(body)) > maxBodyBytes) return fail('本地请求体超过 2 MiB');
        return await request<PersonalResult>(admin ? '/api/admin' : '/api/personal-memory', body);
    } catch { return fail('本地服务未确认结果，请核对后再重试', ['add', 'feedback', 'delete', 'kb create', 'kb remove', 'kb add-file', 'kb delete-file'].includes(command) ? 'UNCERTAIN' : 'UNAVAILABLE'); }
}
