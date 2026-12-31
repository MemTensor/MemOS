import { codexNativeIdentity } from '../adapters/codex-cli/identity.ts';
import { primeMcpIdentity } from '../adapters/prime-agent/mcp.ts';
import { qwenMcpIdentity } from '../adapters/qwen-code/identity.ts';
import { zcodeMcpIdentity } from '../adapters/zcode/identity.ts';
import { serviceRequest } from '../adapters/_shared/client.ts';
import { object, textField } from '../adapters/_shared/transcript.ts';
import { getProfile, integrations } from '../adapters/registry.ts';

type Request=(path:string,body:unknown)=>Promise<unknown>;

/** All adapter results converge here; the installed Agent is an independent ownership check. */
export async function resolveMcpContext(metadata:unknown,agentType='codex-cli',env:NodeJS.ProcessEnv=process.env,request:Request=serviceRequest):Promise<string> {
    getProfile(agentType);
    let meta=object(metadata);
    if (meta.agentType!==undefined&&meta.agentType!==agentType) return '';
    const adapter=integrations.get(agentType);
    if (adapter) {
        const call=await adapter.mcpIdentity(meta,env);
        if (!call) return '';
        meta=call;
    }
    let native:Record<string,unknown>|undefined;
    if (agentType==='codex-cli' && ('threadId' in meta || 'x-codex-turn-metadata' in meta)) {
        native=codexNativeIdentity(meta);
        if(!native)return '';
    } else if (agentType==='qwen-code' && 'qwen-code/invocation' in meta) {
        native=qwenMcpIdentity(meta);
        if(!native)return '';
    } else if (agentType==='zcode' && ('session_id' in meta || 'turn_id' in meta || 'com.zcode/request-context' in meta)) {
        native=zcodeMcpIdentity(meta);
        if(!native)return '';
    }
    for(const key of ['nativeSessionId','nativeTurnId']) {
        if (key in meta && (typeof meta[key]!=='string' || !meta[key].trim() || native?.[key]!==undefined && native[key]!==meta[key])) return '';
    }
    const sessions:Record<string,string|undefined>={
        'claude-code':env.CLAUDE_CODE_SESSION_ID,'copilot-cli':env.COPILOT_AGENT_SESSION_ID,
        'deepseek-harness':env.DSH_SESSION_ID,'prime-agent':env.RLM_SESSION_ID,
    };
    const nativeSessionId=meta.nativeSessionId??native?.nativeSessionId??textField(meta,'sessionId')??sessions[agentType];
    const nativeTurnId=meta.nativeTurnId??native?.nativeTurnId;
    if ('sessionId' in meta && meta.sessionId!==nativeSessionId) return '';
    if(sessions[agentType]&&nativeSessionId!==sessions[agentType])return '';
    let identity:Record<string,unknown>;
    if ('context' in meta && (typeof meta.context!=='string'||!meta.context)) return '';
    if (typeof meta.context==='string'&&meta.context) {
        identity={agentType,context:meta.context,
            ...(typeof nativeSessionId==='string'?{nativeSessionId}:{}),
            ...(typeof nativeTurnId==='string'?{nativeTurnId}:{})};
    } else if (agentType==='prime-agent' && env.RLM_SESSION_ID) {
        const prime=await primeMcpIdentity(env,meta,request);
        if (!prime) return '';
        identity=prime;
    } else if (typeof nativeSessionId==='string'&&typeof nativeTurnId==='string') {
        identity={agentType,nativeSessionId,nativeTurnId};
    } else {
        const toolCallId=textField(meta,'claudecode/toolUseId','toolCallId','tool_use_id');
        if(!nativeSessionId||!toolCallId)return '';
        const result=object(await request('/api/mcp-context',{agentType,nativeSessionId,toolCallId}));
        if(typeof result.context!=='string'||!result.context)return '';
        identity={agentType,nativeSessionId,context:result.context};
    }
    const {context}=object(await request('/api/mcp-bind-context',identity));
    return typeof context==='string'?context:'';
}
