import { readKey } from './tool-evidence.ts';
import type { TraceInput } from '../types.ts';
import { filterSkillRecords, parseSkillArgs, skillCommand, type SkillRead } from '../_shared/skill-records.ts';

/** Cursor's Hook and transcript paths use the same native tool contracts. */
function identify(tool: string, input: unknown, skills?: ReadonlySet<string>): SkillRead | undefined {
  const args = parseSkillArgs(input);
  if (tool === 'Read' || tool === 'read_file') {
    const path = args.path ?? args.file_path ?? args.filePath;
    return typeof path === 'string' ? { path } : undefined;
  }
  if (tool === 'Shell') return skillCommand(args.command, skills);
  return undefined;
}

export function filterCursorSkills<T extends TraceInput>(records: T[], skills?: ReadonlySet<string>): T[] {
  return filterSkillRecords(records, (tool, args) => identify(tool, args, skills), skills).map((record, index) => {
    const source = records[index]!;
    if (record.message?.role === 'assistant' && source.sourceId.startsWith('hook:')) {
      const fn = parseSkillArgs(parseSkillArgs(source.message?.tool_calls?.[0]).function);
      const key = readKey(fn.name, fn.arguments) ?? parseSkillArgs(source.raw).cursorReadKey;
      if (typeof key === 'string' && /^[a-f0-9]{64}$/.test(key)) return { ...record, raw: { ...parseSkillArgs(record.raw), cursorReadKey: key } };
    }
    return record;
  });
}
