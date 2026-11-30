import type { TraceInput } from '../types.ts';
import { filterSkillRecords, parseSkillArgs, skillCommand, type SkillRead } from '../_shared/skill-records.ts';

/** Claude's explicit file and shell readers. */
function identify(tool: string, input: unknown, skills?: ReadonlySet<string>): SkillRead | undefined {
  const args = parseSkillArgs(input);
  if (tool === 'Read') {
    const path = args.file_path ?? args.path;
    return typeof path === 'string' ? { path } : undefined;
  }
  if (tool === 'Bash') return skillCommand(args.command, skills);
  return undefined;
}

export function filterClaudeSkills<T extends TraceInput>(records: T[], skills?: ReadonlySet<string>): T[] {
  return filterSkillRecords(records, (tool, args) => identify(tool, args, skills), skills);
}
