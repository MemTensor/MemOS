import { object, textField } from '../_shared/transcript.ts';

/** Qwen's ACP execution scope is carried on each local stdio MCP call. */
export function qwenMcpIdentity(metadata: unknown) {
    const invocation = object(object(metadata)['qwen-code/invocation']);
    const nativeSessionId = textField(invocation, 'sessionId');
    const nativeTurnId = textField(invocation, 'promptId');
    if (invocation.version !== 1 || !nativeSessionId?.trim() || !nativeTurnId?.trim()) return;
    return { agentType: 'qwen-code', nativeSessionId, nativeTurnId };
}
