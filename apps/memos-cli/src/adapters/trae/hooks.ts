import type { AgentEvent } from '../types.ts';
import { object } from '../_shared/transcript.ts';
import { toolHook } from '../_shared/tool-hook.ts';

export function traeHook(event:AgentEvent,name:string) {
 const raw=object(event.raw);
 return toolHook(event,name,{...raw,tool_name:raw.tool_name??raw.llm_tool_name});
}
