import { integrations } from '../adapters/registry.ts';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { packageModule } from '../runtime/paths.ts';
import { primeMcpServer } from '../adapters/prime-agent/install.ts';
import { prepareCodexMcp } from '../adapters/codex-cli/config.ts';
import { prepareJsonMcp, prepareBlockMcp, prepareMcpRemoval, assertMcpTomlAvailable, type McpConfig } from './config.ts';
import { installPath, readText, skillRoot, type InstallPlan } from '../adapters/_shared/install-files.ts';

/** Installation policy only. Existing registrations remain active when this is false. */
export const USE_MCP = true;

export class McpConfigurationUnavailable extends Error {}

interface Options {
    home: string;
    executable: string;
    entry: string;
    path(relative: string): string;
    dshHome?: string;
}

/** Configuration destinations are host contracts, never an identity-capability whitelist. */
const jsonTargets: Record<string, { path: string; keys: string[] }> = {
    'claude-code': { path: '.claude.json', keys: ['mcpServers', 'memos'] },
    'cursor-cli': { path: '.cursor/mcp.json', keys: ['mcpServers', 'memos'] },
    'copilot-cli': { path: '.copilot/mcp-config.json', keys: ['mcpServers', 'memos'] },
    'qwen-code': { path: '.qwen/settings.json', keys: ['mcpServers', 'memos'] },
    'kimi-code': { path: '.kimi-code/mcp.json', keys: ['mcpServers', 'memos'] },
    'factory-droid': { path: '.factory/mcp.json', keys: ['mcpServers', 'memos'] },
    'zcode': { path: '.zcode/cli/config.json', keys: ['mcp', 'servers', 'memos'] },
    'antigravity-cli': { path: '.gemini/config/mcp_config.json', keys: ['mcpServers', 'memos'] },
    'antigravity-app': { path: '.gemini/config/mcp_config.json', keys: ['mcpServers', 'memos-app'] },
    'devin-cli': { path: '.config/devin/mcp_config.json', keys: ['mcpServers', 'memos'] },
    'deepagents-dcode': { path: '.deepagents/.mcp.json', keys: ['mcpServers', 'memos'] },
    'workbuddy': { path: '.workbuddy/mcp.json', keys: ['mcpServers', 'memos'] },
    'cline-cli': { path: '.cline/data/settings/cline_mcp_settings.json', keys: ['mcpServers', 'memos'] },
    'pi': { path: '.pi/agent/mcp.json', keys: ['mcpServers', 'memos'] },
    'prime-agent': { path: '.prime/agent/settings.json', keys: ['mcpServers', 'memos'] },
};

export async function prepareMcpInstallation(plan: InstallPlan, options: Options) {
    if (plan.id === 'doubao-work') return;
    for (const field of ['codexConfig', 'mcpConfig']) if (plan.previous[field]) plan.manifest![field] = plan.previous[field];
    if (!USE_MCP) return;
    const args = [options.entry, '--agent', plan.id];
    const server = { command: options.executable, args };
    if (plan.id === 'codex-cli') {
        if (plan.manifest!.codexShellOnly) return;
        const prior = plan.previous.codexConfig as Parameters<typeof prepareCodexMcp>[3];
        const prepared = await prepareCodexMcp(prior?.path ?? options.path('.codex/config.toml'), options.executable, options.entry, prior);
        plan.manifest!.codexConfig = prepared.config;
        plan.configs.push(prepared.write);
    } else if (plan.id === 'grok-build') {
        const path = options.path('.grok/config.toml');
        const text = await readText(path) ?? '';
        const previous = plan.previous.mcpConfig as McpConfig | undefined;
        let active = previous;
        if (previous) {
            if (previous.agentType !== plan.id || previous.format !== 'block' || !previous.block)
                throw new Error('Invalid Grok MCP ownership record');
            if (await installPath(previous.path) !== await installPath(path)) {
                await prepareMcpRemoval(plan);
                active = undefined;
            } else if (!text.includes(previous.block) && !text.includes('memos-project-memory:mcp:grok-build')) {
                // A missing registration can be recreated only in an unoccupied slot.
                active = undefined;
            } else active = { ...previous, path };
        }
        assertMcpTomlAvailable(active?.block ? text.replace(active.block, '') : text);
        await prepareBlockMcp({ ...plan, previous: { ...plan.previous, mcpConfig: active } }, path, `[mcp_servers.memos]\ncommand = ${JSON.stringify(options.executable)}\nargs = ${JSON.stringify(args)}`);
    } else if (plan.id === 'deepseek-harness') {
        const native = plan.manifest!.dshConfig as { path: string } | undefined;
        const path = native?.path ?? join(options.dshHome ?? join(options.home, '.dsh'), 'cordis.patch.yml');
        const text = plan.configs.find(file => file.path === path)?.text ?? await readText(path) ?? '';
        // An empty-list placeholder cannot precede an appended YAML patch.
        const existing = plan.configs.find(file => file.path === path);
        if (existing && /^\s*\[\s*\]\s*$/.test(text)) existing.text = '';
        const bridge = fileURLToPath(packageModule('adapters/deepseek-harness/mcp'));
        await prepareBlockMcp(plan, path, `- insert:\n    - id: memos-mcp\n      name: ${JSON.stringify(bridge)}\n      config:\n        command: ${JSON.stringify(options.executable)}\n        args: ${JSON.stringify(args)}`);
    } else if (['opencode-v1', 'opencode-v2', 'kilo-cli'].includes(plan.id)) {
        const root = plan.id === 'kilo-cli' ? options.path('.config/kilo')
            : dirname(skillRoot(plan.manifest!, options.path('.config/opencode/skills')));
        const candidates = plan.id === 'kilo-cli' ? ['kilo.jsonc','kilo.json','opencode.json'] : ['opencode.jsonc','opencode.json'];
        let path=join(root,candidates[1]!);
        for(const candidate of candidates){const selected=join(root,candidate);if(await readText(selected)!==null){path=selected;break;}}
        await prepareJsonMcp(plan, path, ['mcp', 'memos'], { type: 'local', command: [options.executable, ...args], enabled: !['opencode-v1','opencode-v2'].includes(plan.id) });
    } else if (plan.id === 'trae') {
        const root = process.platform === 'darwin' ? 'Library/Application Support/Trae CN' : process.platform === 'win32' ? 'AppData/Roaming/Trae CN' : '.config/Trae CN';
        await prepareJsonMcp(plan, options.path(root + '/User/mcp.json'), ['mcpServers', 'memos'], server);
    } else if (plan.id === 'qwenwork-cn') {
        const skills = skillRoot(plan.manifest!, options.path('.qwenworkcn/skills'));
        await prepareJsonMcp(plan, join(dirname(skills), 'mcp.json'), ['mcpServers','memos'], server);
    } else if (plan.id === 'codebuddy-cli') {
        const paths = ['.codebuddy/.mcp.json', '.codebuddy/mcp.json', '.codebuddy.json'].map(options.path);
        let path = paths[0]!;
        for (const candidate of paths) if (await readText(candidate) !== null) { path = candidate; break; }
        await prepareJsonMcp(plan, path, ['mcpServers', 'memos'], server);
    } else {
        const target = integrations.get(plan.id)?.mcpTarget ?? jsonTargets[plan.id];
        if (!target) throw new McpConfigurationUnavailable(`MCP configuration destination for ${plan.id} still requires host-specific verification`);
        const entry = plan.id === 'pi' ? {...server,enabled:false} : plan.id === 'copilot-cli' ? { ...server, type: 'local', tools: ['*'] } : plan.id === 'prime-agent' ? primeMcpServer(server) : server;
        await prepareJsonMcp(plan, options.path(target.path), target.keys, entry);
    }
    plan.manifest!.mcp = { status: 'configured' };
}
