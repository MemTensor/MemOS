import type { TraceInput } from '../types.ts';
import { filterSkillRecords, parseSkillArgs, skillCommand, type SkillRead } from '../_shared/skill-records.ts';

function identify(tool: string, value: unknown, skills?: ReadonlySet<string>): SkillRead | undefined {
  const args = parseSkillArgs(value);
  if (tool === 'read' || tool === 'str_replace_editor' && args.command === 'view') {
    const path = args.file_path ?? args.path;
    return typeof path === 'string' ? { path } : undefined;
  }
  if (['bash', 'pwsh', 'bash_persistent', 'pwsh_persistent'].includes(tool)) {
    const command = args.command;
    if (typeof command === 'string' || Array.isArray(command) && command.every(part => typeof part === 'string')) return skillCommand(command as string | string[], skills);
  }
  return undefined;
}

export function filterDshSkills<T extends TraceInput>(records: T[], skills?: ReadonlySet<string>): T[] {
  return filterSkillRecords(records, (tool, args) => identify(tool, args, skills), skills);
}
