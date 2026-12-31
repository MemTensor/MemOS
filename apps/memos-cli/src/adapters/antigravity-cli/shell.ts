import type { ShellAdapter } from '../shell-registry.ts';
import { object, textField } from '../_shared/transcript.ts';

export const shell: ShellAdapter = {
    commandKey: 'CommandLine',
    input(raw) {
        const call = object(raw.toolCall);
        if (call.name !== 'run_command') return;
        return { tool: object(call.args), sessionId: textField(raw, 'conversationId', 'sessionId'),
            turnId: textField(raw, 'turn_id', 'turnId'), callId: textField(call, 'id') };
    },
    accepts() { return true; },
    update(_tool, command) { return { overwrite: { CommandLine: command } }; },
};
