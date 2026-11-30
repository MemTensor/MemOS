import type { TraceInput } from '../types.ts';
import { filterSkillRecords, parseSkillArgs, skillCommand, type SkillRead } from '../_shared/skill-records.ts';

/** Copilot's file and shell readers use different argument names. */
function identify(tool: string, value: unknown, skills?: ReadonlySet<string>): SkillRead | undefined {
  const args = parseSkillArgs(value);
  if (['view', 'read', 'read_file'].includes(tool)) {
    const path = args.path ?? args.file_path;
    return typeof path === 'string' ? { path } : undefined;
  }
  if (['bash', 'powershell', 'shell'].includes(tool)) {
    const command = args.command ?? args.cmd;
    if (typeof command === 'string' || Array.isArray(command) && command.every(part => typeof part === 'string')) return skillCommand(command as string | string[], skills);
  }
  return undefined;
}

export function filterCopilotSkills<T extends TraceInput>(records: T[], skills?: ReadonlySet<string>): T[] {
  return filterSkillRecords(records, (tool, args) => identify(tool, args, skills), skills);
}
