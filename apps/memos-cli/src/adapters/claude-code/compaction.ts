import { object, textField } from '../_shared/transcript.ts';

/** One pass over one Claude transcript. Only a manual boundary and its summary
 * establish the prompt ID for the local command and its following echo. */
export function createClaudeCompactionFilter() {
  let boundary: Record<string, unknown> | undefined;
  let prompt: string | undefined;
  let command = false;
  return (raw: Record<string, unknown>): boolean => {
    if (raw.type === 'system' && raw.subtype === 'compact_boundary') {
      boundary = object(raw.compactMetadata).trigger === 'manual' ? raw : undefined;
      prompt = undefined;
      command = false;
      return true;
    }
    const internal = internalClaudeRecord(raw);
    if (!boundary || raw.isMeta === true || !['user', 'assistant'].includes(String(raw.type))) return internal;
    const id = textField(raw, 'promptId', 'prompt_id', 'turn_id');
    const message = object(raw.message);
    if (raw.sessionId === boundary.sessionId && raw.type === 'user' && message.role === 'user' && id) {
      if (internal && raw.isCompactSummary === true && (!raw.parentUuid || !boundary.uuid || raw.parentUuid === boundary.uuid)) {
        prompt = id;
        return true;
      }
      if (prompt === id && !raw.promptSource && !raw.turnOrigin && typeof message.content === 'string') {
        if (!command && /^<command-name>\/compact<\/command-name>\s*<command-message>compact<\/command-message>\s*<command-args>[^]*<\/command-args>$/.test(message.content)) {
          command = true;
          return true;
        }
        if (command && /^<local-command-stdout>[^]*<\/local-command-stdout>$/.test(message.content)) {
          boundary = undefined;
          return true;
        }
      }
    }
    boundary = undefined;
    return internal;
  };
}

export function internalClaudeRecord(raw: Record<string,unknown>) {
  return raw.type === 'api-request-blob' || raw.type === 'user' && object(raw.message).role === 'user' && raw.isCompactSummary === true;
}
