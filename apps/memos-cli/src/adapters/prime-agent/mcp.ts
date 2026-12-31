import { object } from '../_shared/transcript.ts';
import { activePrimeTurn } from './skill.ts';

/** Prime reuses a stdio process across turns and sends no per-call identity. */
export async function primeMcpIdentity(env: NodeJS.ProcessEnv, meta: Record<string, unknown>,
  request: (path: string, body: unknown) => Promise<unknown>) {
  // A call-specific identity must never be replaced with the session's current turn.
  if (['toolCallId', 'tool_use_id', 'claudecode/toolUseId'].some(key => key in meta)) return;
  const event = await activePrimeTurn(env).catch(() => undefined);
  if (!event || (meta.nativeTurnId !== undefined && meta.nativeTurnId !== event.nativeTurnId)) return;
  const observed = object(await request('/api/events', event));
  if (!observed.sessionId || !observed.conversationId) return;
  const { agentType, nativeSessionId, nativeTurnId } = event;
  return { agentType, nativeSessionId, nativeTurnId };
}
