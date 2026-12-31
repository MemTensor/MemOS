import type { AgentEvent } from '../types.ts';
import { object } from '../_shared/transcript.ts';
import { toolHook } from '../_shared/tool-hook.ts';

export function devinHook(event:AgentEvent,name:string) {
 const raw=object(event.raw);
 if(name==='PostToolUse'&&object(raw.tool_response).success===false)name='PostToolUseFailure';
 return toolHook(event,name,raw);
}

export function devinWorkspace(env:NodeJS.ProcessEnv) {
 return env.DEVIN_PROJECT_DIR;
}
