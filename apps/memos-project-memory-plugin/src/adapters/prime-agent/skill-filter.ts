import type { TraceInput } from '../types.ts';
import { filterSkillRecords, parseSkillArgs, skillCommand, memosSkillPath, type SkillRead } from '../_shared/skill-records.ts';

function pythonRead(code: string, skills?: ReadonlySet<string>): SkillRead | undefined {
  // Only starts in executable text count. Quoted examples (including triple
  // quotes) and comments are not file reads; no Python code is evaluated here.
  const executable = new Uint8Array(code.length);
  for (let index = 0; index < code.length;) {
    const char = code[index]!;
    if (char === '#') { while (index < code.length && code[index] !== '\n') index++; continue; }
    if (char === '"' || char === "'") {
      const quote = code.startsWith(char.repeat(3), index) ? char.repeat(3) : char;
      index += quote.length;
      while (index < code.length) {
        if (code[index] === '\\') { index += 2; continue; }
        if (code.startsWith(quote, index)) { index += quote.length; break; }
        index++;
      }
    } else executable[index++] = 1;
  }
  const reads = [...code.matchAll(/(?<![\w.])(?:open|(?:pathlib\.)?Path)\(\s*(["'])([^"'\n]+)\1\s*\)\.(?:read|read_text)\([^)]*\)/g)]
    .filter(match => executable[match.index] === 1);
  const read = reads.find(match => memosSkillPath(match[2], skills));
  return read?.[2] ? { path: read[2] } : undefined;
}

function identify(tool: string, value: unknown, skills?: ReadonlySet<string>): SkillRead | undefined {
  const args = parseSkillArgs(value);
  if (['read', 'read_file'].includes(tool)) {
    const path = args.path ?? args.file_path;
    return typeof path === 'string' ? { path } : undefined;
  }
  if (['shell', 'bash', 'exec_command'].includes(tool)) {
    const command = args.command ?? args.cmd;
    if (typeof command === 'string' || Array.isArray(command) && command.every(part => typeof part === 'string')) return skillCommand(command as string | string[], skills);
  }
  if (tool === 'python_repl' && typeof args.code === 'string') return pythonRead(args.code, skills);
  return undefined;
}

export function filterPrimeSkills<T extends TraceInput>(records: T[], skills?: ReadonlySet<string>): T[] {
  return filterSkillRecords(records, (tool, args) => identify(tool, args, skills), skills);
}
