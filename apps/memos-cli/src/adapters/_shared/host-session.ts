/** These are alternate current-host routes, never ordinary shell configuration. */
export const routingEnvironmentKeys = [
 'KIMI_CODE_SESSION_ID','MCP_VM_CONVERSATION_ID','DOUBAO_OFFICE_ANSWER_MESSAGE_ID','CODEX_THREAD_ID','DSH_SESSION_ID',
 'COPILOT_AGENT_SESSION_ID','RLM_SESSION_ID','MEMOS_PM_BIND_SESSION','MEMOS_PM_BIND_CONTEXT',
 'MEMOS_PM_SESSION_ID','MEMOS_PM_CONVERSATION_ID','QWEN_CODE_CLI','QWEN_CODE_SESSION_ID','QWEN_CODE_PROMPT_ID','MEMOS_PM_TOOL_CALL',
] as const;

export function readHostSession(value: string | undefined) {
    if (!value) return;
    try {
        const identity = JSON.parse(value);
        if (!identity || typeof identity !== 'object' || Array.isArray(identity)
            || Object.keys(identity).sort().join(',') !== 'agentType,nativeSessionId'
            || typeof identity.agentType !== 'string' || typeof identity.nativeSessionId !== 'string') return;
        return { agentType: identity.agentType as string, nativeSessionId: identity.nativeSessionId as string };
    } catch { return; }
}
