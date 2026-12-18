import { basename } from 'node:path';
import { fileURLToPath } from 'node:url';
import { packageModule } from '../../runtime/paths.ts';
import type { InstallPlan } from '../_shared/install-files.ts';

const quote = (path: string) => "'" + path.replaceAll("'", "'\\''") + "'";

export function prepareDoubaoSkills(files: InstallPlan['writes'], executable: string) {
  const cli = [executable, fileURLToPath(packageModule('adapters/doubao-work/cli'))].map(quote).join(' ');
  const instructions = [
    'In Doubao Work local computer mode, use Bash. Replace the leading `memos` in every CLI example with `' + cli + '`. Run each command separately. Never guess IDs, set identity variables or read local databases.',
    'If the command reports CONTEXT_MISSING, stop and report that the current turn could not be verified.',
  ];
  for (const file of files) {
    // Only the Doubao copy of the shared Skills should describe the CLI route.
    if (basename(file.path) === 'SKILL.md') {
      file.text = file.text
        .replace(/^In Codex, Claude Code and WorkBuddy Desktop,.*\n\nOn other hosts,.*\n\n/m, '')
        .replace(/^Use `search_project_memory`[\s\S]*?(?=^## Retrieval in this plugin)/m, '')
        .replace(/^# .+$/m, heading => [heading, ...instructions].join('\n\n'));
    } else {
      file.text = file.text
        .replace(/^(?:With the native tool,|Native `memos` tools |For the native `memos` tool,).*(?:\n\n|\n?$)/gm, '')
        .replace('`get_source_messages` and `memos messages` send', '`memos messages` sends')
        .replace('MCP returns messages under `data.messages`; the CLI', 'The CLI')
        .replace(' in the CLI or `result_ref` in MCP', '')
        .replace('MCP source retrieval and `memos messages` both default to 20 messages and accept at most 50. Use MCP `limit` or CLI', '`memos messages` defaults to 20 messages and accepts at most 50. Use')
        .replace('either `memos status` or MCP `get_task_status` (parameter `task_id`). Both check', '`memos status`. It checks')
        .replace('project CLI/MCP', 'project CLI');
    }
    file.text = file.text.replace(/^memos /gm, () => cli + ' ');
  }
}
