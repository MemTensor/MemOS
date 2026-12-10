import { createInterface } from 'node:readline';
import { serviceRequest } from '../_shared/client.ts';
import { object } from '../_shared/transcript.ts';
import { nativeMemos, memosToolDescription, memosToolSchema } from '../_shared/native-memos-tool.ts';

type NativeIdentity = { agentType: 'codex-cli'; nativeSessionId: string; nativeTurnId: string };
interface Dependencies {
  context: (identity: NativeIdentity) => Promise<string>;
  run: (args: string[], context: string) => Promise<unknown>;
}
interface Reply { jsonrpc: '2.0'; id: string | number | null; result?: any; error?: { code: number; message: string } }

/** Identity is supplied by Codex for each call, never by the model's tool arguments. */
export function codexNativeIdentity(metadata: unknown): NativeIdentity | undefined {
  const meta = object(metadata), turn = object(meta['x-codex-turn-metadata']);
  const session = meta.threadId, nativeTurn = turn.turn_id;
  if (typeof session !== 'string' || !session.trim() || typeof nativeTurn !== 'string' || !nativeTurn.trim()) return;
  if ([turn.thread_id, turn.session_id].some(value => value !== undefined && value !== session)) return;
  return { agentType: 'codex-cli', nativeSessionId: session, nativeTurnId: nativeTurn };
}

async function context(identity: NativeIdentity): Promise<string> {
  const result = object(await serviceRequest('/api/bind-context', identity));
  return typeof result.context === 'string' ? result.context : '';
}
const defaults: Dependencies = { context, run: nativeMemos };
const toolError = (message: string) => ({ content: [{ type: 'text', text: message }], isError: true });

/** Minimal stdio MCP surface: a single thin adapter around the existing CLI business router. */
export async function handleCodexMcp(input: unknown, dependencies: Dependencies = defaults): Promise<Reply | undefined> {
  const request = object(input);
  if (!Object.hasOwn(request, 'id')) return;
  const id = typeof request.id === 'string' || typeof request.id === 'number' ? request.id : null;
  const reply = (result: unknown): Reply => ({ jsonrpc: '2.0', id, result });
  if (request.jsonrpc !== '2.0' || id === null || typeof request.method !== 'string') return { jsonrpc: '2.0', id, error: { code: -32600, message: 'Invalid Request' } };
  if (request.method === 'initialize') return reply({ protocolVersion: object(request.params).protocolVersion ?? '2025-03-26', capabilities: { tools: {} }, serverInfo: { name: 'memos', version: '0.1.0' } });
  if (request.method === 'ping') return reply({});
  if (request.method === 'tools/list') return reply({ tools: [{ name: 'memos', description: memosToolDescription, inputSchema: memosToolSchema }] });
  if (request.method !== 'tools/call') return { jsonrpc: '2.0', id, error: { code: -32601, message: 'Method not found' } };
  const params = object(request.params), args = object(params.arguments);
  if (params.name !== 'memos' || Object.keys(args).length !== 1 || !Array.isArray(args.args) || !args.args.every(value => typeof value === 'string')) return reply(toolError('Provide only the MemOS command args as an array of strings.'));
  const identity = codexNativeIdentity(params._meta);
  if (!identity) return reply(toolError('This execution lacks valid host context.'));
  try {
    const token = await dependencies.context(identity);
    if (!token) return reply(toolError('This execution lacks valid host context.'));
    const result = await dependencies.run(args.args, token);
    return reply({ content: [{ type: 'text', text: JSON.stringify(result) }], ...(object(result).ok === false ? { isError: true } : {}) });
  } catch {
    // Transport/runtime failures must not echo private identifiers from exception messages.
    return reply(toolError('MemOS is unavailable; retry later.'));
  }
}

if (import.meta.main) {
  const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
  for await (const line of lines) {
    let reply: Reply | undefined;
    try { reply = await handleCodexMcp(JSON.parse(line)); }
    catch { reply = { jsonrpc: '2.0', id: null, error: { code: -32700, message: 'Parse error' } }; }
    if (reply) process.stdout.write(JSON.stringify(reply) + '\n');
  }
}
