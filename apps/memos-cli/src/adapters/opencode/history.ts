import { realpathSync, statSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { openCodeDatabasePath } from './paths.ts';
import { v1Reader } from '../opencode-v1/history.ts';
import { v2Reader } from '../opencode-v2/history.ts';

export type NativeSource = { path: string; nativeSessionId: string; cwd: string; readerIdentity?: string };
export type LegacySource = (id: string) => string | undefined;

function fileIdentity(path: string) {
  const info = statSync(path,{bigint:true});
  return [info.dev,info.ino,info.birthtimeNs].join(':');
}

/** Resolve again on every read, including a frozen manifest or a direct session lookup. */
export function openCodeSource(agentType: string, options: {home?:string}, selected?: NativeSource) {
  const reader = agentType === 'opencode-v1' ? v1Reader : agentType === 'opencode-v2' ? v2Reader : undefined;
  if (!reader) return;
  const path = openCodeDatabasePath(agentType,options);
  if (!path) return;
  let db: DatabaseSync | undefined;
  let accepted = false;
  try {
    if (selected && realpathSync(selected.path) !== realpathSync(path)) return;
    const identity = fileIdentity(path);
    db = new DatabaseSync(path,{readOnly:true});
    if (identity !== fileIdentity(path)) return;
    db.exec('BEGIN');
    const tables = new Set(db.prepare("SELECT name FROM sqlite_master WHERE type='table'").all().map(r=>String(r.name)));
    const schema = reader.schema(db,tables);
    if (!schema) return;
    const table = reader.sessions;
    const readerIdentity = [agentType,reader.revision,schema,identity].join(':');
    if (selected) {
      if (selected.readerIdentity && selected.readerIdentity !== readerIdentity) return;
      const row = db.prepare(`SELECT directory FROM ${table} WHERE id=?`).get(selected.nativeSessionId);
      if (!row || row.directory !== selected.cwd) return;
    }
    accepted = true;
    return {path,db,table,readerIdentity,schema,reader};
  } catch (error) {
    if (['ENOENT','ENOTDIR'].includes((error as NodeJS.ErrnoException).code ?? '')) return;
    throw error;
  } finally {
    if (!accepted) db?.close();
  }
}

export function openCodeSources(agentType: string, options: {home?:string}, matches: (cwd:string)=>boolean): NativeSource[] {
  const source = openCodeSource(agentType,options);
  if (!source) return [];
  const {db,table,path,readerIdentity}=source;
  try {
    return db.prepare(`SELECT id,directory FROM ${table}`).all().flatMap(row=>{
      if(typeof row.id !== 'string' || !row.id || typeof row.directory !== 'string' || !matches(row.directory)) return [];
      return [{path,readerIdentity,nativeSessionId:row.id,cwd:row.directory}];
    });
  } finally {db.close();}
}

export function ownsOpenCodeSource(agentType:string, options:{home?:string}, selected:NativeSource) {
  const source=openCodeSource(agentType,options,selected);
  source?.db.close();
  return !!source;
}
