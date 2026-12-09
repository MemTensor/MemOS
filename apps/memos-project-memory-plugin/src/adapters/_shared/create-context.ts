import type { AgentEvent } from '../types.ts';
import { serviceRequest } from './client.ts';

export type CreateIdentity = Pick<AgentEvent, 'agentType' | 'nativeSessionId' | 'cwd' | 'event' | 'nativeTurnId' | 'turnKey' | 'parentNativeSessionId'> & { createdAt?: string };
export interface CreateCallContext { createContext: string; createIdentifiers: string }
export type CreateContextRequest = (identity: CreateIdentity) => Promise<CreateCallContext>;

/** Unbound hosts may disclose identity metadata, never transcript or prompt bodies. */
export function createIdentity(event: CreateIdentity): CreateIdentity {
  const { agentType, nativeSessionId, cwd, event: kind, nativeTurnId, turnKey, parentNativeSessionId, createdAt } = event;
  return { agentType, nativeSessionId, cwd, event: kind,
    ...(nativeTurnId ? { nativeTurnId } : {}), ...(turnKey ? { turnKey } : {}),
    ...(parentNativeSessionId ? { parentNativeSessionId } : {}), ...(createdAt ? { createdAt } : {}) };
}

export const requestCreateContext: CreateContextRequest = identity => serviceRequest('/api/create-context', createIdentity(identity));
