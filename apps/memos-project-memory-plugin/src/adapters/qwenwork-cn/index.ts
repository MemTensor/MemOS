import { runHook } from '../_shared/hooks.ts';
import { qwenworkToolHook } from './tools.ts';
export { profile } from './profile.ts';
if (import.meta.main) await runHook('qwenwork-cn', qwenworkToolHook);
