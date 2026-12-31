import type { AdapterProfile } from './types.ts';
import * as p0 from './claude-code/profile.ts';
import * as p1 from './codex-cli/profile.ts';
import * as p2 from './cursor-cli/profile.ts';
import * as p3 from './copilot-cli/profile.ts';
import * as p4 from './grok-build/profile.ts';
import * as p5 from './qwen-code/profile.ts';
import * as p6 from './kimi-code/profile.ts';
import * as p7 from './factory-droid/profile.ts';
import * as p8 from './zcode/profile.ts';
import * as p9 from './trae/profile.ts';
import * as p10 from './antigravity-cli/profile.ts';
import * as p11 from './devin-cli/profile.ts';
import * as p12 from './deepagents-dcode/profile.ts';
import * as p13 from './workbuddy/profile.ts';
import * as p14 from './codebuddy-cli/profile.ts';
import * as p15 from './opencode-v1/profile.ts';
import * as p16 from './opencode-v2/profile.ts';
import * as p17 from './kilo-cli/profile.ts';
import * as p18 from './cline-cli/profile.ts';
import * as p19 from './pi/profile.ts';
import * as p20 from './prime-agent/profile.ts';
import * as p21 from './deepseek-harness/profile.ts';
import * as doubaoWork from './doubao-work/profile.ts';
import * as qwenwork from './qwenwork-cn/profile.ts';
import * as antigravityApp from './antigravity-app/profile.ts';
import * as cowork from './claude-cowork/profile.ts';

export const integrations = new Map([[cowork.profile.id, cowork]]);
const adapters: {profile:AdapterProfile;events?:string[]}[] = [p0, p1, p2, p3, p4, p5, p6, p7, p8, p9, p10, p11, p12, p13, p14, p15, p16, p17, p18, p19, p20, p21, antigravityApp, doubaoWork, qwenwork, ...integrations.values()];
export const profiles = adapters.map(adapter => adapter.profile);
export const hookEvents: Record<string,string[]> = Object.fromEntries(
  adapters.flatMap(adapter => adapter.events ? [[adapter.profile.id,adapter.events]] : [])
);
export const defaultAdapterIds = [
 'codex-cli', 'antigravity-app', 'deepseek-harness', 'claude-code', 'cursor-cli', 'copilot-cli',
 'grok-build', 'workbuddy', 'opencode-v1', 'opencode-v2', 'pi', 'prime-agent',
 'doubao-work', 'qwenwork-cn', 'kimi-code', 'claude-cowork',
];
export function getProfile(id: string) {
 const profile=profiles.find(item=>item.id===id);
 if (!profile) throw new Error(`Unknown adapter: ${id}`);
 return profile;
}
