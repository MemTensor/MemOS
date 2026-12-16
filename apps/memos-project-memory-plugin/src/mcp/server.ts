import { createInterface } from 'node:readline';
import { serviceRequest } from '../adapters/_shared/client.ts';
import { object } from '../adapters/_shared/transcript.ts';
import { cursorMcpRequest } from '../adapters/cursor-cli/mcp.ts';
import { grokMcpRequest } from '../adapters/grok-build/mcp.ts';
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
const toolError = (message: string, code = 'INVALID_INPUT') => ({ content: [{ type: 'text', text: message }], isError: true,
    structuredContent: { ok:false, status:code, data:null, error:{message,code} } });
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
    const params = object(request.params);
    const args = params.arguments === undefined ? {} : params.arguments;
    const error = validateMcpCall(params.name, args);
    if (error)
        return reply(toolError(error));
    try {
        const context = await dependencies.context(params._meta);
        if (!context)
            return reply(toolError('This execution lacks valid host context.', 'CONTEXT_MISSING'));
        const result = await dependencies.run(String(params.name), object(args), context);
        return reply({ content: [{ type: 'text', text: JSON.stringify(result) }], structuredContent: result, ...(object(result).ok === false ? { isError: true } : {}) });
    }
    catch (error) {
        const code = object(error).code;
        if (code === 'PAYLOAD_TOO_LARGE') return reply(toolError('MCP request exceeds the local size limit.', code));
        if (code === 'CONTEXT_EXPIRED' || code === 'CONTEXT_MISMATCH') return reply(toolError('This execution lacks valid host context.', code));
        return reply(toolError('MemOS is unavailable; check existing write receipts before retrying.', 'UNAVAILABLE'));
    }
}
export async function serveMcp(agentType = 'codex-cli') {
    const dependencies = {...defaults, context:(metadata:unknown)=>resolveMcpContext(metadata,agentType)};
    const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
    for await (const line of lines) {
        let reply: Reply | undefined;
        try {
            const input = JSON.parse(line);
            const adapted = agentType === 'cursor-cli' ? cursorMcpRequest(input)
                : agentType === 'grok-build' ? grokMcpRequest(input) : undefined;
            reply = adapted ? await handleMcp(adapted.input, { ...dependencies, context: adapted.context }) : await handleMcp(input, dependencies);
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
