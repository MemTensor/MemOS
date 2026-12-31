import type { ShellAdapter } from '../shell-registry.ts';
import { object, textField } from '../_shared/transcript.ts';

export const shell: ShellAdapter = {
    input(raw) {
        if (typeof raw.tool_name !== 'string' || !['Shell', 'Bash', 'bash'].includes(raw.tool_name)) return;
        return { tool: object(raw.tool_input), sessionId: textField(raw, 'conversation_id'),
            turnId: textField(raw, 'generation_id'), callId: textField(raw, 'tool_use_id') };
    },
    update(tool, command) { return { permission: 'allow', updated_input: { ...tool, command } }; },
};
