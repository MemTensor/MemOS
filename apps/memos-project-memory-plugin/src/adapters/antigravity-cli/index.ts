import { runHook } from '../_shared/hooks.ts';
import { hostShellHook } from '../_shared/shell.ts';
export { profile } from './profile.ts';
if (import.meta.main) await runHook('antigravity-cli',(name,input)=>hostShellHook('antigravity-cli',name,input));
