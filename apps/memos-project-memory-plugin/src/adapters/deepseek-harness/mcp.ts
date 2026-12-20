import { StdioMcpClient } from '../../mcp/client.ts';
import { mcpTools } from '../../mcp/tools.ts';
import { object } from '../_shared/transcript.ts';

export const name = 'memos-project-memory-mcp';
export const inject = ['tools'];
interface Context {
    bail(name: string, execution: any): unknown;
    effect(setup: () => () => Promise<void>): unknown;
    tools: { register(tool: Record<string, any>): () => void };
}

/** DSH's tool presentation delegates to standard MCP; only private call identity is host-specific. */
export async function apply(ctx: Context, config: { command: string; args: string[]; env?: Record<string, string> }) {
    if (typeof config.command !== 'string' || !Array.isArray(config.args) || config.args.some(value => typeof value !== 'string'))
        throw new Error('Invalid MemOS MCP launch configuration');
    // One MCP process serves multiple DSH sessions. Per-process session hints cannot describe its callers.
    const client = new StdioMcpClient({ ...config, env: { ...process.env, ...config.env, DSH_SESSION_ID: undefined } });
    const disposers: Array<() => void> = [];
    let active = true;
    ctx.effect(() => async () => { active = false; for (const dispose of disposers) dispose(); await client.close(); });
    try {
        const tools = await client.listTools();
        if (!active) return;
        if (tools.length !== mcpTools.length || new Set(tools.map(tool => tool.name)).size !== mcpTools.length || tools.some(tool => !mcpTools.some(known => known.name === tool.name)))
            throw new Error('Unexpected MemOS MCP tool list');
        for (const tool of tools) {
            disposers.push(ctx.tools.register({
                name: 'mcp__memos__' + tool.name,
                description: tool.description ?? '',
                parameters: tool.inputSchema,
                output: {
                    schema: { type: 'object', properties: { content: { type: 'array', items: {} }, structuredContent: {} }, required: ['content'], additionalProperties: false },
                    render: (_args: unknown, value: any) => value.content,
                },
                async execute(args: unknown, execution: any) {
                    const context = active && ctx.bail('memos/mcp-context', execution);
                    if (typeof context !== 'string' || !context) throw new Error('This execution lacks valid host context.');
                    const result = await client.callTool(tool.name, args, { agentType: 'deepseek-harness', context }, execution.signal);
                    if (result.isError) throw new Error(result.content.map((block: unknown) => object(block).text ?? '').join('\n'));
                    return { content: result.content, ...(result.structuredContent !== undefined ? { structuredContent: result.structuredContent } : {}) };
                },
            }));
        }
    } catch (error) {
        for (const dispose of disposers.splice(0)) dispose();
        await client.close();
        throw error;
    }
}
