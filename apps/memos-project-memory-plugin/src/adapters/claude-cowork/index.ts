import { stdin, stdout } from 'node:process';
import { text } from 'node:stream/consumers';
import { Bridge, type Send } from '../_shared/native-bridge.ts';
import { adapterConfigured } from '../_shared/installation.ts';
import { contextWorkMs, withDeadline } from '../_shared/deadline.ts';
import { object, textField } from '../_shared/transcript.ts';
import { hookSession } from './projects.ts';
import { turns } from './capture.ts';
import { profile } from './profile.ts';
import { registerTool } from './mcp.ts';

export async function hook(input: Record<string, unknown>, home?: string, send?: Send) {
  const name = textField(input, 'hook_event_name');
  if (!name || input.agent_id || !adapterConfigured(profile.id, home)) return;
  const session = await hookSession(input, home);
  if (!session) return;
  const {nativeSessionId: id, cwd} = session;
  if (name === 'PreToolUse') return registerTool(input, session);
  const bridge = new Bridge(profile.agentId, cwd, send);
  if (name === 'SessionStart') {
    const response = await bridge.start(id);
    if (!response.overviewDelivered && response.recallAllowed !== false && response.context) {
      await bridge.delivered(id);
      return {hookSpecificOutput: {hookEventName: name, additionalContext: response.context}};
    }
    return;
  }
  const key = textField(input, 'prompt_id');
  if (name === 'UserPromptSubmit') {
    const prompt = textField(input, 'prompt');
    if (!key || !prompt) return;
    // The host writes the original user row asynchronously. Never fabricate a
    // second message or a timestamp from the prompt callback.
    const response = await bridge.turn(id, key, [], prompt);
    if (response.recallAllowed !== false && response.context)
      return {hookSpecificOutput: {hookEventName: name, additionalContext: response.context}};
    return;
  }
  if (name === 'SessionEnd') {
    await bridge.dispatch(id, 'session-end', [], key);
    return;
  }
  // Recovery picks up a late transcript after Desktop finishes writing it.
  if (name !== 'Stop' || !key) return;
  for await (const turn of turns(session)) {
    if (turn.key !== key) continue;
    if (turn.completedAt) await bridge.dispatch(id, 'turn-end', turn.records, key);
    return;
  }
}

if (import.meta.main) {
  try {
    const input = object(JSON.parse(await text(stdin)));
    const output = await withDeadline(Date.now() + contextWorkMs, () => hook(input));
    if (output) stdout.write(JSON.stringify(output));
  } catch {
    // The host must remain usable on a malformed payload or unavailable local service.
    process.stderr.write('[memos-project-memory] Cowork hook unavailable\n');
  }
}
