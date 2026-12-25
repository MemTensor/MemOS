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
        .replace(/^In Codex, .*run each .*\n\nOn other hosts,.*\n\n/m, '')
        .replace(/^# .+$/m, heading => [heading, ...instructions].join('\n\n'));
    } else {
      file.text = file.text.replace(/^(?:With the native tool,|Native `memos` tools |For the native `memos` tool,).*(?:\n\n|\n?$)/gm, '');
    }
    file.text = file.text
      .replace('For CLI or native `memos`,', 'For CLI,')
      .replace(' Use absolute local paths with the native tool.', '')
      .replace(/^- The native `memos` tool uses .*\n/m, '')
      .replace(/^Native `memos` arguments\n\n```json[\s\S]*?```\n\n/m, '')
      .replace(/^memos /gm, () => cli + ' ');
  }
}
