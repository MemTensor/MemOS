import type { SearchIdentity } from '../server/search-identity.ts';
import type { PluginService } from '../server/service.ts';

/** A host records the exact tool owner before execution. Ambiguous reused IDs stay unusable. */
export async function mcpToolContext(service: PluginService, input: Record<string, unknown>, search?: SearchIdentity) {
    if (!input || typeof input !== 'object' || Array.isArray(input)) return {context:''};
    const {agentType, nativeSessionId, toolCallId, context} = input;
    if (Object.keys(input).some(key=>!['agentType','nativeSessionId','toolCallId','context'].includes(key))
        || [agentType,nativeSessionId,toolCallId].some(value=>typeof value!=='string'||!value.trim())) return {context:''};
    if (context !== undefined) {
        const identity=await service.mcpContext(context);
        if (!identity || identity.agentType!==agentType || identity.nativeSessionId!==nativeSessionId) return {context:''};
        service.store.db.prepare(`INSERT INTO mcp_tool_contexts(agentType,nativeSessionId,toolCallId,context,receivedAt) VALUES(?,?,?,?,?)
            ON CONFLICT(agentType,nativeSessionId,toolCallId) DO UPDATE SET context=CASE WHEN context=excluded.context THEN context ELSE '' END`)
            .run(String(agentType),String(nativeSessionId),String(toolCallId),String(context),new Date().toISOString());
    }
    const row=service.store.row('SELECT context FROM mcp_tool_contexts WHERE agentType=? AND nativeSessionId=? AND toolCallId=?',String(agentType),String(nativeSessionId),String(toolCallId));
    const identity=row && await service.mcpContext(row.context, search);
    return {context:identity&&identity.agentType===agentType&&identity.nativeSessionId===nativeSessionId?String(row!.context):''};
}
