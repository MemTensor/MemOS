import type { TraceInput } from '../types.ts';
import { object } from './transcript.ts';
import { isAbsolute, resolve } from 'node:path';
import { filterToolRecords } from './bind-records.ts';

export interface SkillRead { path: string }
export type SkillMatcher = (tool: string, args: unknown) => SkillRead | undefined;
const memosNames = new Set(['memos-project-memory', 'memos-create-project-space', 'memos-bind-project-space',
  'memos-list-project-spaces', 'memos-unbind-project-space', 'memos-doubao-project-memory']);

export function parseSkillArgs(value: unknown): Record<string, unknown> {
  if (typeof value === 'string') { try { return object(JSON.parse(value)); } catch { return {}; } }
  return object(value);
}

export function skillFileName(value: unknown): string | undefined {
  if (typeof value !== 'string' || /[\n\r\0]/.test(value)) return;
  const parts = value.replace(/\\/g, '/').split('/');
  if (parts.at(-1) !== 'SKILL.md') return;
  const name = parts.at(-2);
  return name && !['.', '..', '~'].includes(name) ? name : 'unknown';
}

export function memosSkillPath(path: unknown, skills?: ReadonlySet<string>): boolean {
  if (typeof path !== 'string') return false;
  if (isAbsolute(path) && skills?.has(resolve(path))) return true;
  const name = skillFileName(path);
  return !!name && memosNames.has(name) && /(?:^|\/)skills\/(?:\.system\/)?[^/]+\/SKILL\.md$/.test(path.replace(/\\/g, '/'));
}

const literal = (word: string) => word.startsWith("'") ? word.slice(1, -1)
  : word.startsWith('"') ? (() => { try { return String(JSON.parse(word)); } catch { return ''; } })() : word;

function readArguments(reader: string, args: string[], skills?: ReadonlySet<string>): SkillRead | undefined {
  if (!/^(?:(?:\/usr)?\/bin\/)?(?:cat|head|tail|sed|bat|more|get-content)$/i.test(reader)) return;
  const programs = new Set<number>();
  if (/(?:^|\/)sed$/i.test(reader)) {
    args.forEach((word, index) => {
      if (/^-[nErzu]*[ef]$/.test(word) || word === '--expression' || word === '--file') programs.add(index + 1);
    });
    const explicit = programs.size > 0 || args.some(word => /^--(?:expression|file)=/.test(word) || /^-[nErzu]*[ef].+/.test(word));
    if (!explicit) programs.add(args.findIndex(word => !word.startsWith('-')));
  }
  const path = args.find((word, index) => !programs.has(index) && !/[$`]/.test(word) && memosSkillPath(word, skills));
  return path ? { path } : undefined;
}

/** Match explicit reads in the complete command, not shell branches or output boundaries.
 * Quoted prose and comments are consumed separately so examples are not executable reads. */
export function skillCommand(value: unknown, skills?: ReadonlySet<string>): SkillRead | undefined {
  if (Array.isArray(value) && value.every(word => typeof word === 'string')) {
    if (/(?:^|\/)(?:ba|z|fi)?sh$/.test(value[0] ?? '') && /^-[a-z]*c$/.test(value[1] ?? '') && value.length === 3) return skillCommand(value[2], skills);
    return readArguments(value[0] ?? '', value.slice(1), skills);
  }
  if (typeof value !== 'string' || value.includes('<<')) return;
  // A declaration is not evidence that its body executed; leave scripts opaque.
  if (/\bfunction\s+[\w-]+|\b[\w-]+\s*\(\s*\)\s*\{/.test(value)) return;
  const reads = /(?:^|(?<=[;|&\r\n]))[ \t]*((?:(?:\/usr)?\/bin\/)?(?:cat|head|tail|sed|bat|more|get-content)|"(?:(?:\/usr)?\/bin\/)?(?:cat|head|tail|sed|bat|more|get-content)"|'(?:(?:\/usr)?\/bin\/)?(?:cat|head|tail|sed|bat|more|get-content)')(?=[ \t]|$)((?:[ \t]+(?:"(?:\\.|[^"\\])*"|'[^']*'|[^\s;|&<>]+))*)|"(?:\\.|[^"\\])*"|'[^']*'|#[^\r\n]*/gi;
  for (const match of value.matchAll(reads)) {
    if (!match[1]) continue;
    const args = (match[2]!.match(/"(?:\\.|[^"\\])*"|'[^']*'|\S+/g) ?? []).map(literal);
    const read = readArguments(literal(match[1]), args, skills);
    if (read) return read;
  }
}

/** Only owned reads are removed, mechanically paired by their native call identity. */
export function filterSkillRecords<T extends TraceInput>(records: T[], identify: SkillMatcher, skills?: ReadonlySet<string>): T[] {
  return filterToolRecords(records, (tool, input) => {
    const args = parseSkillArgs(input), name = tool.split(/[.:/]/).at(-1)?.toLowerCase();
    if (['skill', 'get_skill', 'use_skill'].includes(name ?? '')) {
      const skill = args.skill_name ?? args.skill ?? args.name;
      return typeof skill === 'string' && (memosNames.has(skill) || skills?.has(skill) === true);
    }
    const read = identify(tool, input);
    return !!read?.path && memosSkillPath(read.path, skills);
  }, 'memos-skill-read');
}
