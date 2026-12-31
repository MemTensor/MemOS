import { object } from '../_shared/transcript.ts';
type NativeIdentity = {
    agentType: 'codex-cli';
    nativeSessionId: string;
    nativeTurnId: string;
};
/** Identity is supplied by Codex for each call, never by the model's tool arguments. */
export function codexNativeIdentity(metadata: unknown): NativeIdentity | undefined {
    const meta = object(metadata), turn = object(meta['x-codex-turn-metadata']);
    const session = meta.threadId, nativeTurn = turn.turn_id;
    if (typeof session !== 'string' || !session.trim() || typeof nativeTurn !== 'string' || !nativeTurn.trim())
        return;
    if ([turn.thread_id, turn.session_id].some(value => value !== undefined && value !== session))
        return;
    return { agentType: 'codex-cli', nativeSessionId: session, nativeTurnId: nativeTurn };
}
