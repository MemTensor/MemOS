import { runHook } from '../_shared/hooks.ts';
import { hostShellHook } from '../_shared/shell.ts';
export { profile } from './profile.ts';
if (import.meta.main) await runHook('workbuddy', (name, input) => hostShellHook('workbuddy', name, input));
