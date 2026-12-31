import { realpathSync, statSync } from 'node:fs';
import { isAbsolute, join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { isoTime } from '../_shared/transcript.ts';

/** Read one anchored turn from ZCode's own database. Never use the callback's
 * transcript path, cwd, or a timestamp range to choose the database or message. */
export function zcodeTurn(home:string|undefined,session:string,turn:string) {
  if (!home || !isAbsolute(home) || !session.trim() || !turn.trim()) return;
  let db:DatabaseSync|undefined;
  try {
    const path = join(realpathSync(home),'.zcode/cli/db/db.sqlite');
    if (realpathSync(path)!==path || !statSync(path).isFile()) return;
    db = new DatabaseSync(path,{readOnly:true});
    db.exec('PRAGMA trusted_schema=OFF; BEGIN');
    const rows = db.prepare(`SELECT id,json_extract(data,'$.role') AS role,
        json_extract(data,'$.time.created') AS created,json_extract(data,'$.parentID') AS parent,
        json_extract(data,'$.anchor.origin') AS origin,json_extract(data,'$.semantics.kind') AS kind,
        json_extract(data,'$.finish') AS finish
      FROM message WHERE session_id=? AND json_extract(data,'$.anchor.turnId')=?
        AND coalesce(json_extract(data,'$.synthetic'),0)=0`).all(session,turn);
    const users = rows.filter(r=>r.role==='user' && r.origin==='realUser' && r.kind==='user_prompt');
    if (users.length!==1) return;
    const user = users[0]!;
    const replies = rows.filter(r=>r.role==='assistant' && r.parent===user.id
      && r.kind==='assistant_response' && r.finish==='stop');
    const parts = db.prepare(`SELECT json_extract(data,'$.text') AS text FROM part
      WHERE session_id=? AND message_id=? AND json_extract(data,'$.type')='text'
        AND coalesce(json_extract(data,'$.synthetic'),0)=0 ORDER BY sequence`);
    function read(row:typeof user) {
      const time = isoTime(row.created);
      if (!time || typeof row.id!=='string' || !row.id) return;
      const values = parts.all(session,row.id);
      if (!values.length || values.some(part=>typeof part.text!=='string')) return;
      return {id:row.id,text:values.map(part=>part.text).join(''),time};
    }
    return {user:read(user),assistant:replies.length===1 ? read(replies[0]!) : undefined};
  } catch {
    // A missing, locked or different schema leaves the message undated.
    return;
  } finally { db?.close(); }
}
