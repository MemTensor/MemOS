import { isAbsolute, join, resolve } from 'node:path';
import { readFile } from 'node:fs/promises';
import type { EventResult } from '../types.ts';
import { serviceRequest } from '../_shared/client.ts';
import { primePaths, readPrimeSession } from './sessions.ts';

type Request = (path: string, body?: unknown) => Promise<any>;

/** Called from Prime's Python/shell tool, which inherits its durable RLM_SESSION_ID. */
export async function searchPrimeMemory(query: string, env: NodeJS.ProcessEnv = process.env, request: Request = serviceRequest) {
  if (!query.trim()) throw new Error('查询内容不能为空');
  const id = env.RLM_SESSION_ID;
  if (!id || !/^[\w-]+$/.test(id)) throw new Error('缺少 Prime 当前原生会话身份；请从 Prime Agent 工具内执行');
  const source = await readPrimeSession(join(primePaths(undefined, env).sessions, id + '.jsonl'));
  const turn = source.turns.find(turn => turn.key === source.currentTurn);
  if (!turn || turn.completedAt) throw new Error('Prime 当前会话没有可用的执行中用户轮');
  const context: EventResult = await request('/api/events', { agentType: 'prime-agent', nativeSessionId: id,
    cwd: source.cwd, event: 'turn-start', nativeTurnId: turn.key, raw: { primeNative: true } });
  if (!context.sessionId || !context.conversationId)
    return { ok: false, status: 'UNAVAILABLE', data: null, error: { message: '当前 Prime Agent 项目记忆未激活' } };
  const result = await request('/api/search', { sessionId: context.sessionId, conversationId: context.conversationId, query });
  return { ...result, overview: context.overview };
}

/** Shared native identity resolution for creation, binding and local space listing. */
export async function primeSpaceContext(env: NodeJS.ProcessEnv, request: Request): Promise<string> {
  const id = env.RLM_SESSION_ID;
  if (!id || !/^[\w-]+$/.test(id)) throw new Error('缺少 Prime 当前原生会话身份；请从 Prime Agent 工具内执行');
  const text = await readFile(join(primePaths(undefined, env).sessions, id + '.jsonl'), 'utf8');
  if (!text.endsWith('\n')) throw new Error('Prime 当前会话元数据尚未完整落盘');
  const rows = text.split('\n').filter(line => line.trim());
  const header = JSON.parse(rows.shift() ?? '{}');
  if (header.type !== 'session' || header.id !== id || typeof header.cwd !== 'string' || !isAbsolute(header.cwd))
    throw new Error('Prime 会话头缺少可靠身份或项目目录');
  type Turn = { id: string; ended: boolean };
  const owners = new Map<string, Turn | undefined>(), seen = new Map<string, string>();
  let current: Turn | undefined;
  for (const line of rows) {
    const row = JSON.parse(line);
    if (typeof row.id !== 'string') throw new Error('Prime 原生记录缺少稳定 ID');
    if (seen.has(row.id)) { if (seen.get(row.id) !== line) throw new Error('Prime 原生记录 ID 内容冲突'); continue; }
    seen.set(row.id, line);
    if (row.parentId != null && (typeof row.parentId !== 'string' || !owners.has(row.parentId))) throw new Error('Prime 原生记录父链不完整');
    let turn = typeof row.parentId === 'string' ? owners.get(row.parentId) : undefined;
    if (row.type === 'message' && row.message?.role === 'user') {
      if (typeof row.timestamp !== 'string' || !Number.isFinite(Date.parse(row.timestamp))) throw new Error('Prime 当前用户轮缺少可靠时间');
      turn = { id: row.id, ended: false };
    } else if (turn && row.type === 'tool_started') turn.ended = false;
    else if (turn && row.type === 'message' && row.message?.role === 'assistant')
      turn.ended = ['stop', 'length'].includes(String(row.message.stopReason));
    owners.set(row.id, turn); current = turn;
  }
  if (!current || current.ended) throw new Error('Prime 当前会话没有可用的执行中用户轮');
  const identity = await request('/api/create-context', { agentType: 'prime-agent', nativeSessionId: id,
    cwd: resolve(header.cwd), event: 'turn-start', nativeTurnId: current.id, createdAt: new Date().toISOString() });
  return typeof identity.createContext === 'string' ? identity.createContext : '';
}
