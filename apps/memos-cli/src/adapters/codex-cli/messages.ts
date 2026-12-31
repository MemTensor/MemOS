import { encoded, mcpText } from '../_shared/tool-result.ts';
import type { Message } from '../types.ts';
import { messageMetadata, object } from '../_shared/transcript.ts';

const controlRows = new Set(['world_state', 'security_risk_score', 'token_usage_record', 'inter_agent_communication_metadata',
  'compacted', 'dynamic_tools_updated', 'inter_agent_communication', 'retained_context', 'realtime_item']);

// Only the formal message or execution is a trace. Input references, frames and
// standalone output IDs never establish a call or an instruction on their own.
export function codexAuxiliary(row: Record<string, unknown>) {
  if (controlRows.has(String(row.type))) return 'control';
  const payload = object(row.payload);
  if (row.type === 'response_item') {
    if (payload.type === 'function_call_output' && payload.call_id == null) return 'standalone_output';
    if (['local_shell_call', 'web_search_call', 'image_generation_call'].includes(String(payload.type))
        && payload.id == null && payload.call_id == null) return 'unidentified_hosted_call';
  }
  if (row.type !== 'event_msg') return;
  if (payload.type === 'raw_response_completed' && payload.guardian) return 'control';
  if (payload.type === 'item_completed') {
    const item = object(payload.item);
    if (item.type === 'FunctionCallOutput') return 'standalone_output';
    if (item.type === 'PlanProgress' || item.type === 'Extension' && /^ui[.]/.test(String(item.kind))) return 'ui_notice';
  }
  if (typeof payload.type === 'string' && /(?:^|_)ui_notification$/.test(payload.type)) return 'ui_notice';
}

// Raw task records can be replayed independently of the live rollout reader.
export function codexMessage(row:Record<string,unknown>): Message | undefined {
  const payload=object(row.payload);
  if (row.type === 'response_item') {
    if (payload.type === 'message' && typeof payload.role === 'string') return { ...payload, role: payload.role, content: payload.content ?? '' } as Message;
    if (payload.type === 'function_call') return { role: 'assistant', content: '', tool_calls: [{id: payload.call_id, type:'function',function:{name:payload.name,arguments:payload.arguments}}] };
    if (payload.type === 'function_call_output' && payload.call_id) return { role: 'tool', content: typeof payload.output === 'string' ? payload.output : JSON.stringify(payload.output), tool_call_id:payload.call_id };
  }
  if (row.type === 'event_msg' && payload.type === 'user_message') return {role:'user',content:typeof payload.message==='string'?payload.message:JSON.stringify(payload.message)};
}

export function codexToolResult(raw:Record<string,unknown>,body:string) {
  const payload=object(raw.payload);
  if(object(payload.item).type==='McpToolCall'||payload.type==='mcp_call')return mcpText(encoded(body));
}

export function codexMetadata(message:Message,raw:unknown):Message {
  const row=object(raw),payload=object(row.payload),item=object(payload.item);
  const native=(value:Record<string,unknown>)=>{
    if(value.type==='UserMessage')return {...value,type:'message',role:'user'};
    if(value.type==='AgentMessage')return {...value,type:'message',role:'assistant'};
    return value;
  };
  const source=native(payload),entry=native(item);
  if(source!==payload||entry!==item)return messageMetadata(message,{...row,payload:{...source,item:entry}});
  const execution = [item.type, payload.type].some(type => ['CommandExecution', 'McpToolCall', 'FileChange', 'ImageView', 'WebSearch', 'SubAgentActivity'].includes(String(type))
    || /^(?:function|custom_tool|web_search|local_shell|computer|image_generation|file_search|code_interpreter|mcp)_call(?:_output)?$/.test(String(type)));
  if(!execution)return messageMetadata(message,raw);
  const executionIds = new Set([item.id, payload.id, payload.call_id, message.tool_call_id,
    ...(Array.isArray(message.tool_calls) ? message.tool_calls.map(call => object(call).id) : [])].filter(value => typeof value === 'string'));
  return messageMetadata(message,raw,executionIds);
}

export const codexReceiptFields = ['root_turn_id', 'turn_attribution'];
