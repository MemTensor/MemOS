import type { Message } from '../adapters/types.ts';
import { stripImages } from '../adapters/_shared/image-content.ts';
import { cloudMessages } from './message-ids.ts';
import { serializeRequest } from './protocol.ts';
import { countUploadText, uploadFragmentKey, type UploadBudget } from './upload-capacity.ts';

/** Packing and sending must measure precisely the same JSON body. */
export function messageRequest(userId: string, session: { id: string; agentType: string }, spaceId: string, messages: Message[]) {
    return explicitMessageRequest(userId, session, spaceId, stripImages(messages));
}

/** Active writes already contain user-selected attachments. Captures always go through messageRequest. */
export function explicitMessageRequest(userId: string, session: { id: string; agentType: string }, spaceId: string, messages: Message[]) {
    return { user_id: userId, conversation_id: session.id, agent_id: session.agentType, space_ids: [spaceId],
        messages: cloudMessages(messages.map(message => {
            const { [uploadFragmentKey]: _, ...wire } = message;
            return wire;
        })), allow_memory_view: ['project'], async_mode: true };
}

export function uploadBudget(limit: number, userId: string, session: Parameters<typeof messageRequest>[1], spaceId: string): UploadBudget {
    return { limit, tokens: messages => countUploadText(serializeRequest('add/message', messageRequest(userId, session, spaceId, messages))) };
}
