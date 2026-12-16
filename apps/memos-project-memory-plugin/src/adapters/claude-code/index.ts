import { runHook } from '../_shared/hooks.ts';
import { claudeShellHook } from './shell-hook.ts';
export { profile } from './profile.ts';
if (import.meta.main) await runHook('claude-code', claudeShellHook);
