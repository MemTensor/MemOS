import { serviceRequest } from '../_shared/client.ts';
import { requestCreateContext } from '../_shared/create-context.ts';
import { textField } from '../_shared/transcript.ts';
import { hookSession, type Session } from './projects.ts';
import { preToolMatcher } from './install.ts';
import { profile } from './profile.ts';

export async function registerTool(input: Record<string, unknown>, {nativeSessionId, cwd}: Session) {
  const nativeTurnId = textField(input, 'prompt_id');
  const toolCallId = textField(input, 'tool_use_id');
  if (!nativeTurnId || !toolCallId || !preToolMatcher.test(String(input.tool_name))) return;

  const identity = {agentType: profile.agentId, nativeSessionId, cwd, nativeTurnId};
  let turn = await requestCreateContext({...identity, event: 'trace-available'});
  // Desktop may publish the CLI-to-project mapping only after UserPromptSubmit.
  if (!turn.mcpContext) turn = await requestCreateContext({...identity, event: 'turn-start'});
  if (turn.mcpContext) await serviceRequest('/api/mcp-context', {
    agentType: profile.agentId, nativeSessionId, toolCallId, context: turn.mcpContext,
  });
}

export async function mcpIdentity(meta: Record<string, unknown>, env: NodeJS.ProcessEnv) {
  const toolCallId = textField(meta, 'claudecode/toolUseId');
  if (!toolCallId) return;
  const session = await hookSession({session_id: env.CLAUDE_CODE_SESSION_ID}, env.HOME);
  if (session) return {nativeSessionId: session.nativeSessionId, toolCallId};
}
