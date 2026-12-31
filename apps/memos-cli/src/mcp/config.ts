import { parseMcpJson, patchMcpJson } from './json-config.ts';
import { readText } from '../adapters/_shared/install-files.ts';
import type { InstallPlan } from '../adapters/_shared/install-files.ts';

export interface McpConfig {
    agentType: string;
    path: string;
    format: 'json' | 'block';
    keys?: string[];
    entry?: unknown;
    block?: string;
}

function configuration(plan: InstallPlan, path: string, before: string | null, text: string) {
    const existing = plan.configs.find(file => file.path === path);
    if (existing) existing.text = text;
    else plan.configs.push({ path, before, text });
}


function parent(root: Record<string, any>, keys: string[], create: boolean) {
    let node = root;
    for (const key of keys.slice(0, -1)) {
        if (!Object.hasOwn(node, key)) {
            if (!create) return;
            node[key] = {};
        }
        if (!node[key] || typeof node[key] !== 'object' || Array.isArray(node[key])) throw new Error('Invalid MCP configuration section: ' + key);
        node = node[key];
    }
    return node;
}

/** A server entry belongs to one Agent and one exact location, independently of other file owners. */
export async function prepareJsonMcp(plan: InstallPlan, path: string, keys: string[], entry: unknown) {
    const before = await readText(path);
    const text = plan.configs.find(file => file.path === path)?.text ?? before;
    // The desktop host creates an empty mcp_config.json before the first server.
    const document = plan.id === 'antigravity-app' && !text?.trim() ? '{}' : text;
    const root = parseMcpJson(document), target = parent(root, keys, true)!;
    const key = keys.at(-1)!;
    const previous = plan.previous.mcpConfig as McpConfig | undefined;
    if (previous && previous.agentType !== plan.id) throw new Error('MCP configuration belongs to another Agent');
    if (previous && (previous.path !== path || previous.format !== 'json' || JSON.stringify(previous.keys) !== JSON.stringify(keys)))
        throw new Error('MCP configuration location changed; uninstall the previous integration before installing to another location');
    if (Object.hasOwn(target, key) && JSON.stringify(target[key]) !== JSON.stringify(previous?.entry))
        throw new Error('MCP registration is user-managed or modified: ' + path);
    configuration(plan, path, before, patchMcpJson(document, keys, entry));
    plan.manifest!.mcpConfig = { agentType: plan.id, path, format: 'json', keys, entry } satisfies McpConfig;
}

export async function prepareBlockMcp(plan: InstallPlan, path: string, body: string) {
    const before = await readText(path);
    let text = plan.configs.find(file => file.path === path)?.text ?? before ?? '';
    const previous = plan.previous.mcpConfig as McpConfig | undefined;
    if (previous && previous.agentType !== plan.id) throw new Error('MCP configuration belongs to another Agent');
    if (previous && (previous.path !== path || previous.format !== 'block'))
        throw new Error('MCP configuration location changed; uninstall the previous integration before installing to another location');
    if (previous?.block) {
        if (!text.includes(previous.block) || text.indexOf(previous.block) !== text.lastIndexOf(previous.block)) throw new Error('MCP configuration block was modified: ' + path);
        text = text.replace(previous.block, '');
    }
    const marker = '# memos-project-memory:mcp:' + plan.id;
    if (text.includes(marker)) throw new Error('MCP configuration block is not owned by this installation: ' + path);
    const block = `\n${marker}:start\n${body}\n${marker}:end\n`;
    configuration(plan, path, before, text + block);
    plan.manifest!.mcpConfig = { agentType: plan.id, path, format: 'block', block } satisfies McpConfig;
}

/** Apply removals to the already-prepared hook edits when the host shares a configuration file. */
export async function prepareMcpRemoval(plan: InstallPlan) {
    const config = plan.previous.mcpConfig as McpConfig | undefined;
    if (!config) return;
    if (config.agentType !== plan.id) throw new Error('MCP configuration ownership conflicts with the target Agent');
    const before = await readText(config.path);
    const current = plan.configs.find(file => file.path === config.path)?.text ?? before;
    if (current === null) return;
    let text: string;
    if (config.format === 'block') {
        if (!config.block || !current.includes(config.block) || current.indexOf(config.block) !== current.lastIndexOf(config.block)) throw new Error('MCP configuration was modified: ' + config.path);
        text = current.replace(config.block, '');
    } else {
        const root = parseMcpJson(current), target = parent(root, config.keys!, false), key = config.keys!.at(-1)!;
        if (!target || !Object.hasOwn(target, key)) return;
        if (JSON.stringify(target[key]) !== JSON.stringify(config.entry)) throw new Error('MCP registration was modified: ' + config.path);
        text = patchMcpJson(current, config.keys!, undefined, true);
    }
    configuration(plan, config.path, before, text);
}

/** Shared conservative TOML collision check; retain the host’s document verbatim. */
export function assertMcpTomlAvailable(text: string) {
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
  if (ownedTable.test(text) || inlineParent.test(text) || dottedServer.test(text) || parentKey) throw new Error('MCP memos registration is not owned by MemOS or uses an unsupported inline parent.');
}
