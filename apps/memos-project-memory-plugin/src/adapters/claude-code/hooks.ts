import { appendFile } from 'node:fs/promises';

export async function exportClaudeSession(nativeSessionId: string, env: NodeJS.ProcessEnv) {
  if (!env.CLAUDE_ENV_FILE) return;
  const session = JSON.stringify({ agentType: 'claude-code', nativeSessionId });
  // Claude sources this for later Bash calls. Never persist a turn credential here.
  // The Codex call that launched Claude cannot also own a later Bash command.
  const isolate = env.CODEX_THREAD_ID && env.CODEX_TOOL_CALL_ID ? 'unset CODEX_TOOL_CALL_ID\n' : '';
  await appendFile(env.CLAUDE_ENV_FILE, "\nexport MEMOS_PM_BIND_SESSION='" + session.replace(/'/g, "'\\''") + "'\n" + isolate);
}

export function claudeProjectFile(path:string) {
 return path.includes('/.claude/projects/');
}
