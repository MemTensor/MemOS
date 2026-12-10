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
  const key = '(?:mcp_servers|"mcp_servers"|\'mcp_servers\')';
  const server = '(?:memos|"memos"|\'memos\')';
  const ownedTable = new RegExp(`^\\s*\\[\\s*${key}\\s*\\.\\s*${server}\\s*(?:\\]|\\.)`, 'm');
  // An inline parent table cannot be extended safely by appending a child table.
  const inlineParent = new RegExp(`^\\s*${key}\\s*=`, 'm');
  const dottedServer = new RegExp(`^\\s*${key}\\s*\\.\\s*${server}\\s*(?:=|\\.)`, 'm');
  let parent = false;
  const parentKey = text.split(/\r?\n/).some(line => {
    if (/^\s*\[/.test(line)) parent = new RegExp(`^\\s*\\[\\s*${key}\\s*\\]`).test(line);
    return parent && new RegExp(`^\\s*${server}\\s*=`).test(line);
  });
  if (ownedTable.test(text) || inlineParent.test(text) || dottedServer.test(text) || parentKey) throw new Error('Codex MCP memos registration is not owned by MemOS or uses an unsupported inline parent.');
  const block = `\n${start}\n[mcp_servers.memos]\ncommand = ${JSON.stringify(executable)}\nargs = [${JSON.stringify(entry)}]\n${end}\n`;
  return { config: { path, block }, write: { path, text: text + block, before } };
}
