import type { TraceInput } from '../types.ts';
import { filterSkillRecords, parseSkillArgs, skillCommand, type SkillRead } from '../_shared/skill-records.ts';

/** WorkBuddy function events and Hook fallbacks share these explicit tool inputs. */
function identify(tool: string, input: unknown, skills?: ReadonlySet<string>): SkillRead | undefined {
  const args = parseSkillArgs(input);
  if (tool === 'Read' || tool === 'read_file') {
    const path = args.path ?? args.file_path;
    return typeof path === 'string' ? { path } : undefined;
  }
  if (tool === 'Bash' || tool === 'Shell') return skillCommand(args.command, skills);
  return undefined;
}

export function filterWorkBuddySkills<T extends TraceInput>(records: T[], skills?: ReadonlySet<string>): T[] {
  return filterSkillRecords(records, (tool, args) => identify(tool, args, skills), skills);
}
