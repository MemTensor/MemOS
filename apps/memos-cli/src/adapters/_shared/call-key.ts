import { createHash } from 'node:crypto';

/** Opaque reference to one host call. Never send raw session IDs to a tool provider. */
export function callKey(sessionId: string, callId: string): string {
    return createHash('sha256').update(JSON.stringify([sessionId, callId])).digest('base64url');
}
