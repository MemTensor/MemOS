import { runHook } from '../_shared/hooks.ts';
import { hostShellHook } from '../_shared/shell.ts';
export { profile } from './profile.ts';
if (import.meta.main) await runHook('workbuddy', async (name,input) => {
  const decision=await hostShellHook('workbuddy',name,input);
  return name==='PreToolUse' ? decision??null : decision;
});
