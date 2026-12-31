#!/usr/bin/env node
import { kimiShellCommand } from '../adapters/kimi-code/tools.ts';
import { run } from './run.ts';
import { outputOptions } from './personal.ts';
import { cliEnvironment } from './context.ts';
import { codexShellCommand } from '../adapters/codex-cli/shell.ts';
import { hostShellCommand } from '../adapters/_shared/shell.ts';
export { run } from './run.ts';
const args = process.argv.slice(2);
if (args[0] === 'doctor' || args[0] === 'restart') {
    process.exitCode = await (await import('./local-service.ts')).runLocal(args);
} else if (args[0] === 'mcp') {
    if (args.length === 1 || args.length === 3 && args[1] === '--agent') await (await import('../mcp/server.ts')).serveMcp(args[2]);
    else {
        process.stderr.write('Usage: memos mcp (stdio transport)\n');
        process.exitCode = args.length === 2 && ['--help', '-h'].includes(args[1]!) ? 0 : 1;
    }
} else {
    const env = await cliEnvironment();
    const result = await kimiShellCommand(args, env) ?? await hostShellCommand(args, env) ?? await codexShellCommand(args, env) ?? await run(args, undefined, env);
    let format: 'json' | 'text' = 'json';
    try { format = outputOptions(args).format; } catch { /* run reports invalid output options. */ }
    if (result.status === 'HELP') {
        process.stdout.write(String((result.data as { text: string }).text));
        if (args.every(arg => arg === '-h' || arg === '--help')) process.stdout.write((await import('./local-service.ts')).serviceHelp);
    } else if (format === 'text') {
        const { data, error } = result;
        const codes = [result.status, error?.httpStatus !== undefined && 'HTTP ' + error.httpStatus,
            error?.businessCode !== undefined && 'code ' + error.businessCode].filter(Boolean).join(' / ');
        process.stdout.write((result.ok
            ? typeof data === 'string' ? data : JSON.stringify(data, null, 2)
            : [codes, error?.message].filter(Boolean).join(' — ')) + '\n');
    } else process.stdout.write(JSON.stringify(result) + '\n');
    process.exitCode = result.ok ? 0 : 1;
}
