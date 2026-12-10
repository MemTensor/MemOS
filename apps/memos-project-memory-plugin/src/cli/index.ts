#!/usr/bin/env node
import { run } from './run.ts';
import { outputOptions } from './personal.ts';
import { cliEnvironment } from './context.ts';
export { run } from './run.ts';
const args = process.argv.slice(2);
const result = await run(args, undefined, await cliEnvironment());
let format: 'json' | 'text' = 'json';
try { format = outputOptions(args).format; } catch { /* run reports invalid output options. */ }
if (result.status === 'HELP') {
    process.stdout.write(String((result.data as { text: string }).text));
} else if (format === 'text') {
    const data = result.data;
    process.stdout.write((result.ok
        ? typeof data === 'string' ? data : JSON.stringify(data, null, 2)
        : result.error?.message ?? result.status) + '\n');
} else process.stdout.write(JSON.stringify(result) + '\n');
process.exitCode = result.ok ? 0 : 1;
