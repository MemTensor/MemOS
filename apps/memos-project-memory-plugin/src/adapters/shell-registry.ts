import { shell as qwenwork } from './qwenwork-cn/shell.ts';
import { shell as workbuddy } from './workbuddy/shell.ts';
import { shell as claude } from './claude-code/shell.ts';
import { shell as cursor } from './cursor-cli/shell.ts';
import { shell as grok } from './grok-build/shell.ts';
import { shell as antigravity } from './antigravity-cli/shell.ts';

type Fields = Record<string, unknown>;
export interface ShellAdapter {
    input(raw: Fields): { tool: Fields; sessionId?: string; turnId?: string; callId?: string } | undefined;
    commandKey?: string;
    parseCommand?(command: string): Promise<string[] | undefined>;
    accepts?(tool: Fields): boolean;
    update(tool: Fields, command: string): unknown;
    boundSession?(env: NodeJS.ProcessEnv): string | undefined;
    approvalMs?: number;
}

export const shellAdapters = new Map<string, ShellAdapter>([
    ['qwenwork-cn', qwenwork], ['workbuddy', workbuddy], ['claude-code', claude], ['cursor-cli', cursor], ['grok-build', grok], ['antigravity-cli', antigravity],
]);

export function shellLifetimeMs(agentType: string) {
    const adapter = shellAdapters.get(agentType);
    if (adapter || agentType === 'codex-cli' || agentType === 'deepseek-harness') return adapter?.approvalMs ?? 60_000;
}
