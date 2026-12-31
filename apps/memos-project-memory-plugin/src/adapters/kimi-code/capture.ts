import { userInputText } from '../_shared/user-input.ts';
import { homedir } from 'node:os';
import { basename, join, resolve, sep } from 'node:path';
import { readFile, readdir } from 'node:fs/promises';
import type { AgentEvent } from '../types.ts';
import { object, transcriptLines, transcriptRows } from '../_shared/transcript.ts';
import { KimiTranscript } from './turn.ts';

async function wirePath(session: string, cwd: string, base: string) {
  if (!session || basename(session) !== session || session === '.' || session === '..') return;
  const root = resolve(base, 'sessions');
  const index = await readFile(join(base, 'session_index.jsonl'), 'utf8').catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return '';
  });
  for (const line of index.trim().split('\n').reverse()) {
    if (!line) continue;
    const row = object(JSON.parse(line));
    if (row.sessionId !== session) continue;
    if (typeof row.sessionDir !== 'string' || typeof row.workDir !== 'string' || resolve(row.workDir) !== resolve(cwd)) return;
    const dir = resolve(row.sessionDir);
    if (dir.startsWith(root + sep) && basename(dir) === session) return join(dir,'agents','main','wire.jsonl');
    return;
  }
  // Older hosts may not have flushed the index. Only a unique exact session is usable.
  const matches: string[] = [];
  for (const key of await readdir(root, {withFileTypes:true})) {
    if (!key.isDirectory()) continue;
    if ((await readdir(join(root,key.name))).includes(session)) matches.push(join(root,key.name,session,'agents','main','wire.jsonl'));
  }
  return matches.length === 1 ? matches[0] : undefined;
}

export async function kimiTranscript(session: string, cwd: string, env: NodeJS.ProcessEnv) {
  const base = env.KIMI_CODE_HOME || join(env.HOME || homedir(),'.kimi-code');
  try {
    const path = await wirePath(session,cwd,base);
    if (!path) return;
    const reader = new KimiTranscript();
    for await (const row of transcriptRows(transcriptLines(path),'kimi-code:'+session)) reader.add(row);
    return reader;
  } catch (error) {
    if (object(error).code !== 'ENOENT') throw error;
  }
}

export async function kimiHook(event: AgentEvent, name: string, env: NodeJS.ProcessEnv) {
  const raw = object(event.raw);
  event.records = [];
  if (event.event === 'session-start') return event;
  const reader = await kimiTranscript(event.nativeSessionId,event.cwd,env);
  if (event.event === 'turn-start') {
    // Submit runs before turn.prompt is journalled. The clock reserves a capture
    // slot only. Tool execution separately requires the actual open wire turn.
    event.nativeTurnId ??= raw.is_steer === true ? reader?.activeKey : reader?.nextTurnId;
    if (event.nativeTurnId) delete event.turnKey;
    return event;
  }
  if (name === 'Interrupt' || name === 'StopFailure') {
    event.event = 'turn-end';
    raw.status = name === 'Interrupt' ? 'cancelled' : 'failed';
  }
  if (!reader) return event;
  const turns = [...reader.turns()];
  const target = event.nativeTurnId ?? turns.at(-1)?.key;
  const turn = turns.find(item => item.key === target);
  if (turn) {
    event.nativeTurnId = turn.key;
    event.records = turn.records;
    if (turn.outcome) raw.status = turn.outcome;
  }
  return event;
}

export function kimiTurnId(raw:Record<string,unknown>) {
 if(Number.isSafeInteger(raw.turn_id)&&Number(raw.turn_id)>=0)return String(raw.turn_id);
}

export function kimiPrompt(value:unknown) {
  return typeof value==='string'||Array.isArray(value)?userInputText(value):'';
}

// Startup uses structured context. Prompt submission consumes plain text.
export function kimiOutput(kind:AgentEvent['event'],name:string,context:string) {
  if(kind==='session-start')return {hookSpecificOutput:{hookEventName:name,additionalContext:context}};
  return kind==='turn-start'?context:'';
}
