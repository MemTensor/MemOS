#!/usr/bin/env node
import { kimiShellCommand } from '../adapters/kimi-code/tools.ts';
import { run } from './run.ts';
import { hasHostIdentity, outputOptions } from './personal.ts';
import { cliEnvironment } from './context.ts';
import { codexShellCommand } from '../adapters/codex-cli/shell.ts';
import { hostShellCommand } from '../adapters/_shared/shell.ts';
import type { UserIdChange } from '../config/config.ts';
export { run } from './run.ts';
const args = process.argv.slice(2);
if (args[0] === 'mcp') {
    if (args.length === 1 || args.length === 3 && args[1] === '--agent') await (await import('../mcp/server.ts')).serveMcp(args[2]);
    else {
        process.stderr.write('Usage: memos mcp (stdio transport)\n');
        process.exitCode = args.length === 2 && ['--help', '-h'].includes(args[1]!) ? 0 : 1;
    }
} else {
    const env = await cliEnvironment();
    let result = await kimiShellCommand(args, env) ?? await hostShellCommand(args, env) ?? await codexShellCommand(args, env) ?? await run(args, undefined, env);
    if (result.status === 'CONFIRMATION_REQUIRED' && result.error && !hasHostIdentity(env)
        && process.stdin.isTTY && process.stderr.isTTY && !args.includes('--confirm-user-id-change')) {
        const change = result.data as UserIdChange;
        const { createInterface } = await import('node:readline/promises');
        const prompt = createInterface({ input: process.stdin, output: process.stderr });
        let answer: string;
        try { answer = await prompt.question(result.error.message + ' Confirm [y/N] '); }
        finally { prompt.close(); }
        result = /^y(es)?$/i.test(answer.trim())
            ? await run([...args, '--confirm-user-id-change', change.confirmationToken], undefined, env)
            : { ok: false, status: 'CANCELLED', data: null, error: { message: 'User ID change cancelled.' } };
    }
    let format: 'json' | 'text' = 'json';
    try { format = outputOptions(args).format; } catch { /* run reports invalid output options. */ }
    if (result.status === 'HELP') {
        process.stdout.write(String((result.data as { text: string }).text));
    } else if (format === 'text') {
        const { data, error } = result;
        const codes = [result.status, error?.httpStatus !== undefined && 'HTTP ' + error.httpStatus,
            error?.businessCode !== undefined && 'code ' + error.businessCode].filter(Boolean).join(' / ');
        const change = result.status === 'CONFIRMATION_REQUIRED' ? data as UserIdChange : undefined;
        const followup = change ? `\nTo confirm: memos config set defaults.user_id '${change.userId}' --confirm-user-id-change '${change.confirmationToken}'` : '';
        process.stdout.write((result.ok
            ? typeof data === 'string' ? data : JSON.stringify(data, null, 2)
            : [codes, error?.message].filter(Boolean).join(' — ')) + followup + '\n');
    } else process.stdout.write(JSON.stringify(result) + '\n');
    process.exitCode = result.ok ? 0 : 1;
}
