import type { DatabaseSync } from 'node:sqlite';
import type { TraceInput } from '../types.ts';
import type { LegacySource } from '../opencode/history.ts';
import { isoTime, object, sourceRow, textField } from '../_shared/transcript.ts';
import { captureRecords } from './extension/capture.ts';

export const v2Reader = {
  sessions: 'session_v2',
  revision: 'v2-2',
  schema(db:DatabaseSync, tables:Set<string>) {
    if (!tables.has('session_v2')) return;
    // Clean v2 databases can have an empty legacy schema. Never import a mixed or migrated store.
    if (tables.has('session') && db.prepare('SELECT 1 FROM session LIMIT 1').get()) return;
    if (!db.prepare('PRAGMA table_info(session_v2)').all().some(c=>c.name==='version')) return;
    if (db.prepare("SELECT 1 FROM session_v2 WHERE version IS NULL OR version NOT GLOB '2.[0-9]*' LIMIT 1").get()) return;
    if (tables.has('session_message')) return 'v2-inline';
    if (!tables.has('message_v2')) return;
    if (!tables.has('part_v2')) return 'v2-message';
    if (db.prepare('PRAGMA table_info(part_v2)').all().some(c=>c.name==='session_id')) return 'v2-parts';
  },
  *turns(db:DatabaseSync, schema:string, session:string, cutoff:string, legacyId:LegacySource) {
    const rows = db.prepare(schema==='v2-inline'
      ? 'SELECT id,type,data,time_created FROM session_message WHERE session_id=? ORDER BY seq'
      : 'SELECT * FROM message_v2 WHERE session_id=? ORDER BY time_created,id');
    const partRows = schema==='v2-parts'
      ? db.prepare('SELECT id,data FROM part_v2 WHERE session_id=? AND message_id=? ORDER BY time_created,id') : undefined;
    let records:TraceInput[]=[], key='', completedAt:string|undefined;
    const finish = () => key && records.length && completedAt ? {key,records,completedAt} : undefined;
    for (const row of rows.iterate(session)) {
      const id=String(row.id);
      const info: Record<string,unknown> = {...object(JSON.parse(String(row.data))), id, sessionID:session};
      const role = row.type ?? textField(info,'role');
      if (role!=='user' && role!=='assistant') continue;
      const time=isoTime(object(info.time).created) ?? isoTime(row.time_created);
      if (time && time>cutoff) continue;
      const body=partRows ? partRows.all(session,id).map(part=>({
        ...object(JSON.parse(String(part.data))),id:String(part.id),messageID:id,sessionID:session,
      })) : info.content ?? info.parts ?? info.text;
      const parts=typeof body==='string' || Array.isArray(body) ? body : [];
      if (role==='user') {
        const turn=finish(); if(turn) yield turn;
        records=[]; completedAt=undefined;
        key=info.synthetic || info.isMeta ? '' : id;
      }
      if (!key) continue;
      const legacy = legacyId(id);
      if (legacy) {
        records.push({sourceId:legacy,nativeTurnId:key,raw:{info,parts},
          message:{...info,role,content:parts,...(time && {chat_time:time})}});
      } else records.push(...captureRecords({...sourceRow(info),role,chat_time:time},parts,key));
      const completion=isoTime(object(info.time).completed);
      completedAt=role==='assistant' && completion && completion<=cutoff && info.finish!=='tool-calls' ? completion : undefined;
    }
    const turn=finish(); if(turn) yield turn;
  },
};
