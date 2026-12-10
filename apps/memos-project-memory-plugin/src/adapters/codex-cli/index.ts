import { runHook } from '../_shared/hooks.ts';
import { codexShellHook } from './shell.ts';
export { profile } from './profile.ts';
if (import.meta.main) await runHook('codex-cli', codexShellHook);
