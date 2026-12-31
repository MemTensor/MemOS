import { qwenWorkSubmission } from './qwenwork-cn/hooks.ts';
import { textField } from './_shared/transcript.ts';
import { cursorHook } from './cursor-cli/hooks.ts';
import { codeBuddyHook } from './codebuddy-cli/hooks.ts';
import { dcodeHook, dcodeTranscriptPath } from './deepagents-dcode/hooks.ts';
import type { AgentEvent } from './types.ts';
import { traeHook } from './trae/hooks.ts';
import { zcodeHook } from './zcode/hooks.ts';
import { droidHook } from './factory-droid/hooks.ts';
import { devinHook } from './devin-cli/hooks.ts';
import { antigravityHook } from './antigravity-cli/hooks.ts';
import { qwenHook } from './qwen-code/hooks.ts';
import { grokTranscript } from './grok-build/transcript.ts';

// Return true when the adapter has supplied the complete callback message.
export const hookAdapters:Record<string,(event:AgentEvent,name:string,env:NodeJS.ProcessEnv)=>boolean|void>={
 'cursor-cli':cursorHook,'codebuddy-cli':codeBuddyHook,'deepagents-dcode':dcodeHook,
 trae:traeHook,zcode:zcodeHook,'factory-droid':droidHook,'devin-cli':devinHook,
 'antigravity-cli':antigravityHook,'qwen-code':qwenHook,'grok-build':grokTranscript,
};

export function hookTranscriptPath(event:AgentEvent,raw:Record<string,unknown>,name:string) {
 const agent=event.agentType;
 if(event.event==='session-start'||agent==='cursor-cli')return;
 if(agent==='qwenwork-cn'&&event.event==='turn-start'&&qwenWorkSubmission(raw)!==undefined)return;
 if(agent==='deepagents-dcode')return dcodeTranscriptPath(raw,name);
 return textField(raw,'transcript_path','transcriptPath');
}
