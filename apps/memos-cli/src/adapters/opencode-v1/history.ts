import type { DatabaseSync } from 'node:sqlite';
import type { TraceInput } from '../types.ts';
import type { LegacySource } from '../opencode/history.ts';
import { isoTime, object, sourceRow, textField } from '../_shared/transcript.ts';
import { captureRecords, isContinuation, openCodeTurnOwner } from './extension/capture.ts';

export const v1Reader = {
  sessions: 'session',
  revision: 'v1-2',
  schema(db:DatabaseSync, tables:Set<string>) {
    if (!tables.has('session') || tables.has('session_v2') || !tables.has('message')) return;
    if (!db.prepare('PRAGMA table_info(session)').all().some(c=>c.name==='version')) return;
    if (db.prepare("SELECT 1 FROM session WHERE version IS NULL OR version NOT GLOB '1.[0-9]*' LIMIT 1").get()) return;
    if (!tables.has('part')) return 'v1-inline';
    if (!db.prepare('PRAGMA table_info(part)').all().some(c=>c.name==='session_id')) return;
    return 'v1-parts';
  },
  *turns(db:DatabaseSync, schema:string, session:string, cutoff:string, legacyId:LegacySource) {
    const owner = openCodeTurnOwner('opencode-v1');
    const rows = db.prepare('SELECT id,data,time_created FROM message WHERE session_id=? ORDER BY time_created,id');
    const partRows = schema === 'v1-parts'
      ? db.prepare('SELECT id,data FROM part WHERE session_id=? AND message_id=? ORDER BY time_created,id') : undefined;
    let records:TraceInput[]=[], key='', completedAt:string|undefined;
    const finish = () => key && records.length && completedAt ? {key,records,completedAt} : undefined;
    for (const row of rows.iterate(session)) {
      const id = String(row.id);
      const info: Record<string, unknown> = { ...object(JSON.parse(String(row.data))), id, sessionID:session };
      const role = textField(info,'role');
      if (role !== 'user' && role !== 'assistant') continue;
      const time = isoTime(object(info.time).created) ?? isoTime(row.time_created);
      if (time && time > cutoff) continue;
      const body = partRows ? partRows.all(session,id).map(part=>({
        ...object(JSON.parse(String(part.data))),id:String(part.id),messageID:id,sessionID:session,
      })) : info.content ?? info.parts ?? info.text;
      let parts = typeof body === 'string' || Array.isArray(body) ? body : [];
      const user = owner({...info,role},parts);
      if (!user || (role==='assistant' && user!==key)) continue;
      if (role==='user') {
        const turn=finish(); if(turn) yield turn;
        key=id; records=[];
      }
      if (!key) continue;
      const legacy = legacyId(id);
      if (legacy) {
        // Reuse retained whole-message IDs without reinstating automatic compaction instructions.
        if (role==='user') {
          const visible = (value:unknown) => object(value).type!=='compaction' && !isContinuation(object(value));
          if (Array.isArray(parts)) parts=parts.filter(visible);
          if (Array.isArray(info.content)) info.content=info.content.filter(visible);
          if (Array.isArray(info.parts)) info.parts=info.parts.filter(visible);
        }
        records.push({sourceId:legacy,nativeTurnId:key,raw:{info,parts},
          message:{...info,role,content:parts,...(time && {chat_time:time})}});
      } else records.push(...captureRecords({...sourceRow(info),role,chat_time:time},parts,key));
      const completion=isoTime(object(info.time).completed);
      completedAt=role==='assistant' && completion && completion<=cutoff && info.finish!=='tool-calls' ? completion : undefined;
    }
    const turn=finish(); if(turn) yield turn;
  },
};
