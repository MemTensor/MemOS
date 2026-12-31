import { assertMcpTomlAvailable } from '../../mcp/config.ts';
import { readText } from '../_shared/install-files.ts';

export interface CodexMcpConfig { path: string; block: string }
const start = '# memos-project-memory:codex-mcp:start';
const end = '# memos-project-memory:codex-mcp:end';

export function removeCodexMcp(text: string, previous?: CodexMcpConfig): string {
  if (previous && text.includes(previous.block) && text.indexOf(previous.block) === text.lastIndexOf(previous.block)) {
    const remaining = text.replace(previous.block, '');
    if (!remaining.includes(start) && !remaining.includes(end)) return remaining;
  }
  if (text.includes(start) || text.includes(end)) throw new Error('MemOS Codex MCP configuration was edited; preserve its block before updating.');
  return text;
}

/** Own only a marked table; never serialize or rewrite the user's TOML document. */
export async function prepareCodexMcp(path: string, executable: string, entry: string, previous?: CodexMcpConfig) {
  const before = await readText(path), text = removeCodexMcp(before ?? '', previous);
  assertMcpTomlAvailable(text);
  const block = `\n${start}\n[mcp_servers.memos]\ncommand = ${JSON.stringify(executable)}\nargs = [${JSON.stringify(entry)}, "--agent", "codex-cli"]\n${end}\n`;
  return { config: { path, block }, write: { path, text: text + block, before } };
}
