import { isAbsolute, join, resolve } from 'node:path';
import { readFile } from 'node:fs/promises';
import type { EventResult } from '../types.ts';
import { serviceRequest } from '../_shared/client.ts';
import { primePaths, readPrimeSession } from './sessions.ts';

type Request = (path: string, body?: unknown) => Promise<any>;

// Pin the native entry once. The service validates this same session, project and turn.
export async function activePrimeTurn(env: NodeJS.ProcessEnv) {
  const id = env.RLM_SESSION_ID;
  if (!id || !/^[\w-]+$/.test(id)) throw new Error('Current native Prime session identity is missing; execute from a Prime Agent tool');
  const source = await readPrimeSession(join(primePaths(undefined, env).sessions, id + '.jsonl'));
  const turn = source.turns.find(turn => turn.key === source.currentTurn);
  if (source.partial || !turn?.key.trim() || turn.completedAt || !turn.records[0]?.message?.chat_time)
    throw new Error('The current Prime session has no active user turn');
  return { agentType: 'prime-agent', nativeSessionId: id, cwd: source.cwd,
    event: 'turn-start', nativeTurnId: turn.key, raw: { primeNative: true } } as const;
}

/** Called from Prime's Python/shell tool, which inherits its durable RLM_SESSION_ID. */
export async function searchPrimeMemory(query: string, env: NodeJS.ProcessEnv = process.env, request: Request = serviceRequest) {
  if (!query.trim()) throw new Error('Query must not be empty');
  const event = await activePrimeTurn(env);
  const context: EventResult = await request('/api/events', event);
  if (!context.sessionId || !context.conversationId)
    return { ok: false, status: 'UNAVAILABLE', data: null, error: { message: 'Project memory is not active for the current Prime Agent session' } };
  // Native capture has already observed this exact user. Do not reread the
  // source and accidentally substitute a later input while resolving its token.
  const { context: token } = await request('/api/bind-context', { agentType: event.agentType, nativeSessionId: event.nativeSessionId, nativeTurnId: event.nativeTurnId });
  if (typeof token !== 'string' || !token) return { ok: false, status: 'CONTEXT_MISSING', data: null, error: { message: 'Prime user-turn context is unavailable' } };
  const result = await request('/api/search', { context: token, query });
  return { ...result, overview: context.overview };
}

/** Shared native identity resolution for creation, binding and local space listing. */
export async function primeSpaceContext(env: NodeJS.ProcessEnv, request: Request): Promise<string> {
  const id = env.RLM_SESSION_ID;
  if (!id || !/^[\w-]+$/.test(id)) throw new Error('Current native Prime session identity is missing; execute from a Prime Agent tool');
  const text = await readFile(join(primePaths(undefined, env).sessions, id + '.jsonl'), 'utf8');
  if (!text.endsWith('\n')) throw new Error('Current Prime session metadata has not been fully persisted');
  const rows = text.split('\n').filter(line => line.trim());
  const header = JSON.parse(rows.shift() ?? '{}');
  if (header.type !== 'session' || header.id !== id || typeof header.cwd !== 'string' || !isAbsolute(header.cwd))
    throw new Error('Prime session header lacks reliable identity or a project directory');
  type Turn = { id: string; ended: boolean };
  const owners = new Map<string, Turn | undefined>(), seen = new Map<string, string>();
  let current: Turn | undefined;
  for (const line of rows) {
    const row = JSON.parse(line);
    if (typeof row.id !== 'string') throw new Error('Prime native record lacks a stable ID');
    if (seen.has(row.id)) { if (seen.get(row.id) !== line) throw new Error('Prime native record ID has conflicting content'); continue; }
    seen.set(row.id, line);
    if (row.parentId != null && (typeof row.parentId !== 'string' || !owners.has(row.parentId))) throw new Error('Prime native record parent chain is incomplete');
    let turn = typeof row.parentId === 'string' ? owners.get(row.parentId) : undefined;
    if (row.type === 'message' && row.message?.role === 'user') {
      if (typeof row.timestamp !== 'string' || !Number.isFinite(Date.parse(row.timestamp))) throw new Error('The current Prime user turn lacks a reliable timestamp');
      turn = { id: row.id, ended: false };
    } else if (turn && row.type === 'tool_started') turn.ended = false;
    else if (turn && row.type === 'message' && row.message?.role === 'assistant')
      turn.ended = ['stop', 'length'].includes(String(row.message.stopReason));
    owners.set(row.id, turn); current = turn;
  }
  if (!current || current.ended) throw new Error('The current Prime session has no active user turn');
  const identity = await request('/api/create-context', { agentType: 'prime-agent', nativeSessionId: id,
    cwd: resolve(header.cwd), event: 'turn-start', nativeTurnId: current.id, createdAt: new Date().toISOString() });
  return typeof identity.createContext === 'string' ? identity.createContext : '';
}
