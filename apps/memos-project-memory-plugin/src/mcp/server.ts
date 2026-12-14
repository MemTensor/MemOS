import { createInterface } from 'node:readline';
import { serviceRequest } from '../adapters/_shared/client.ts';
import { object } from '../adapters/_shared/transcript.ts';
import { resolveMcpContext } from './context.ts';
import { mcpTools, validateMcpCall } from './tools.ts';
export interface McpDependencies {
    context(metadata: unknown): Promise<string>;
    run(name: string, args: Record<string, unknown>, context: string): Promise<unknown>;
}
interface Reply {
    jsonrpc: '2.0';
    id: string | number | null;
    result?: any;
    error?: {
        code: number;
        message: string;
    };
}
const defaults: McpDependencies = {
    context: resolveMcpContext,
    run: (name, args, context) => serviceRequest('/api/mcp', { name, arguments: args, context }),
};
const toolError = (message: string) => ({ content: [{ type: 'text', text: message }], isError: true });
/** Shared protocol and transport. Host adapters only supply the private context resolver. */
export async function handleMcp(input: unknown, dependencies: McpDependencies = defaults): Promise<Reply | undefined> {
    const request = object(input);
    if (!Object.hasOwn(request, 'id'))
        return;
    const id = typeof request.id === 'string' || typeof request.id === 'number' ? request.id : null;
    const reply = (result: unknown): Reply => ({ jsonrpc: '2.0', id, result });
    if (request.jsonrpc !== '2.0' || id === null || typeof request.method !== 'string')
        return { jsonrpc: '2.0', id, error: { code: -32600, message: 'Invalid Request' } };
    if (request.method === 'initialize') {
        const proposed = object(request.params).protocolVersion;
        return reply({ protocolVersion: ['2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25'].includes(String(proposed)) ? proposed : '2025-03-26', capabilities: { tools: {} }, serverInfo: { name: 'memos', version: '0.1.0' } });
    }
    if (request.method === 'ping')
        return reply({});
    if (request.method === 'tools/list')
        return reply({ tools: mcpTools });
    if (request.method !== 'tools/call')
        return { jsonrpc: '2.0', id, error: { code: -32601, message: 'Method not found' } };
    const params = object(request.params), error = validateMcpCall(params.name, params.arguments);
    if (error)
        return reply(toolError(error));
    try {
        const context = await dependencies.context(params._meta);
        if (!context)
            return reply(toolError('This execution lacks valid host context.'));
        const result = await dependencies.run(String(params.name), object(params.arguments), context);
        return reply({ content: [{ type: 'text', text: JSON.stringify(result) }], structuredContent: result, ...(object(result).ok === false ? { isError: true } : {}) });
    }
    catch {
        return reply(toolError('MemOS is unavailable; check existing write receipts before retrying.'));
    }
}
export async function serveMcp(agentType = 'codex-cli') {
    const dependencies = {...defaults, context:(metadata:unknown)=>resolveMcpContext(metadata,agentType)};
    const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
    for await (const line of lines) {
        let reply: Reply | undefined;
        try {
            reply = await handleMcp(JSON.parse(line),dependencies);
        }
        catch {
            reply = { jsonrpc: '2.0', id: null, error: { code: -32700, message: 'Parse error' } };
        }
        if (reply)
            process.stdout.write(JSON.stringify(reply) + '\n');
    }
}
if (import.meta.main) {
    const args=process.argv.slice(2);
    if(args.length && (args.length!==2||args[0]!=='--agent'))throw new Error('Usage: memos mcp [--agent <Agent ID>]');
    await serveMcp(args[1]);
}
