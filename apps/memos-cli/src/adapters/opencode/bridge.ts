import { Bridge, sendEvent, type Send } from '../_shared/native-bridge.ts';
import type { CreateIdentity } from '../_shared/create-context.ts';

/** OpenCode-only decoration; other hosts retain the shared Bridge semantics. */
export function captureBridge(agent: string, cwd: string, send: Send = sendEvent) {
  const parents = new Map<string, string>();
  const transport = Object.assign(async (event: Parameters<Send>[0]) => send({ ...event,
    ...(parents.has(event.nativeSessionId) ? { parentNativeSessionId: parents.get(event.nativeSessionId) } : {}) }), {
    stage: send.stage && ((event: Parameters<Send>[0]) => send.stage!({ ...event, parentNativeSessionId: parents.get(event.nativeSessionId) })),
    activation: send.activation && ((agent: string, cwd: string, session?: string) => send.activation!(agent, cwd, session, session ? parents.get(session) : undefined)),
    createContext: send.createContext && ((identity:CreateIdentity) => send.createContext!({ ...identity,
      ...(parents.has(identity.nativeSessionId) ? { parentNativeSessionId: parents.get(identity.nativeSessionId) } : {}) })),
    delivered: send.delivered,
  });
  return { bridge: new Bridge(agent, cwd, transport), parents };
}
