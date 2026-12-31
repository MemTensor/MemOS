import { kimiToolHook } from './tools.ts';
import { runHook } from '../_shared/hooks.ts';
export { profile } from './profile.ts';
if (import.meta.main) await runHook('kimi-code', async (name,input) => {
  await kimiToolHook(name,input);
  return null;
});
