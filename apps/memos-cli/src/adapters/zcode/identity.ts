import { object } from '../_shared/transcript.ts';

/** ZCode mirrors the raw per-call identity. Each supplied copy must be complete and agree. */
export function zcodeMcpIdentity(meta: Record<string, unknown>) {
    const nested = object(meta['com.zcode/request-context']);
    const flat = 'session_id' in meta || 'turn_id' in meta;
    const { session_id: nativeSessionId, turn_id: nativeTurnId } = flat ? meta : nested;
    if (typeof nativeSessionId !== 'string' || !nativeSessionId.trim() ||
        typeof nativeTurnId !== 'string' || !nativeTurnId.trim()) return;
    if ('com.zcode/request-context' in meta &&
        (nested.session_id !== nativeSessionId || nested.turn_id !== nativeTurnId)) return;
    if ('turnId' in meta && meta.turnId !== nativeTurnId) return;
    return { nativeSessionId, nativeTurnId };
}
