import type { TraceInput } from '../types.ts';
import { filterSkillRecords, parseSkillArgs, skillCommand } from '../_shared/skill-records.ts';

/** OpenCode v1/v2 and Kilo share native read/bash tool arguments. */
export function filterOpenCodeSkills<T extends TraceInput>(records: T[], skills?: ReadonlySet<string>): T[] {
  return filterSkillRecords(records, (tool, input) => {
    const args = parseSkillArgs(input);
    if (tool === 'read' && typeof args.filePath === 'string') return { path: args.filePath };
    if (tool === 'bash') return skillCommand(args.command, skills);
    return undefined;
  }, skills);
}
