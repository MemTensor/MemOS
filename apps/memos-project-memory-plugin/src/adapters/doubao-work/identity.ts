/** Read the shell evidence only. The service verifies the IDs against the local host. */
export function doubaoToolIdentity(env: NodeJS.ProcessEnv): { agentType: 'doubao-work'; nativeSessionId: string; answerId: string } | { error: string } | undefined {
    const nativeSessionId = env.MCP_VM_CONVERSATION_ID;
    const answerId = env.DOUBAO_OFFICE_ANSWER_MESSAGE_ID;
    if (nativeSessionId === undefined && answerId === undefined) return;
    if (!nativeSessionId || !/^\d+$/.test(nativeSessionId) || !answerId || !/^\d+$/.test(answerId))
        return { error: 'Current-turn Doubao host identity is required' };
    if (env.QWEN_CODE_SESSION_ID || env.CODEX_THREAD_ID || env.DSH_SESSION_ID || env.COPILOT_AGENT_SESSION_ID || env.RLM_SESSION_ID
        || env.MEMOS_PM_BIND_SESSION || env.MEMOS_PM_BIND_CONTEXT || env.MEMOS_PM_SESSION_ID || env.MEMOS_PM_CONVERSATION_ID)
        return { error: 'Conflicting host identities prevent resolving the current project' };
    return { agentType: 'doubao-work', nativeSessionId, answerId };
}
