import { runHook } from '../_shared/hooks.ts';
import { codexShellHook } from './shell.ts';
export { profile } from './profile.ts';
if (import.meta.main) await runHook('codex-cli', async (name,input) => {
  const decision=await codexShellHook(name,input);
  return name==='PreToolUse' ? decision??null : decision;
});
