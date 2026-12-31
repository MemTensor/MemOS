import { runHook } from '../_shared/hooks.ts';
import { cursorMcpHook } from './mcp.ts';
import { hostShellHook } from '../_shared/shell.ts';
export { profile } from './profile.ts';
if (import.meta.main) await runHook('cursor-cli', async (name, input) => {
    const mcp = await cursorMcpHook(name, input);
    return mcp ?? hostShellHook('cursor-cli', name, input);
});
