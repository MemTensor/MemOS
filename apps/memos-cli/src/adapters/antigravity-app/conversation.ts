import { DatabaseSync } from 'node:sqlite';
import { join } from 'node:path';
import { homedir } from 'node:os';
import { existsSync } from 'node:fs';
import { antigravityProjects } from './projects.ts';
import { object, textField } from '../_shared/transcript.ts';

// Desktop 2.x stores trajectory steps in SQLite. Decode only the public user
// request (14 → 19.2) and visible model text (15 → 20.1), never model reasoning,
// tool payloads, or the environment bundled with the native request.
function field(bytes: Uint8Array, number: number): Uint8Array | undefined {
    let at = 0;
    function integer() {
        let value = 0;
        for (let i=0; i<10 && at<bytes.length; i++) {
            const byte = bytes[at++]!;
            value += (byte & 127) * 2 ** (7*i);
            if (byte < 128) return value;
        }
        throw new Error('Invalid Antigravity step');
    }
    while (at < bytes.length) {
        const tag = integer(), kind = tag % 8;
        if (!tag) return;
        if (kind === 0) { integer(); continue; }
        if (kind === 1 || kind === 5) { at += kind === 1 ? 8 : 4; continue; }
        if (kind !== 2) return;
        const length = integer();
        if (!Number.isSafeInteger(length) || length > bytes.length-at) return;
        if (Math.floor(tag/8) === number) return bytes.subarray(at,at+length);
        at += length;
    }
}
function stepText(payload: unknown, user: boolean) {
    if (!(payload instanceof Uint8Array)) return;
    const body = field(payload,user ? 19 : 20);
    const content = body && field(body,user ? 2 : 1);
    if (content?.length) return new TextDecoder('utf-8',{fatal:true}).decode(content);
}

export function desktopTurn(session: string, home = homedir()) {
    const file = join(home,'.gemini/antigravity/conversations',session+'.db');
    if (!/^[a-f0-9-]{36}$/i.test(session) || !existsSync(file)) return;
    let db: DatabaseSync | undefined;
    try {
        db = new DatabaseSync(file,{readOnly:true});
        db.exec('BEGIN');
        if (db.prepare('SELECT cascade_id FROM trajectory_meta LIMIT 1').get()?.cascade_id !== session) return;
        const user = db.prepare('SELECT idx,step_payload FROM steps WHERE step_type=14 AND status=3 ORDER BY idx DESC LIMIT 1').get();
        const prompt = stepText(user?.step_payload,true);
        if (!user || !prompt?.trim()) return;
        const last = db.prepare('SELECT idx,step_type,status,step_payload FROM steps ORDER BY idx DESC LIMIT 1').get();
        const answer = last?.step_type===15 && last.status===3 ? stepText(last.step_payload, false) : undefined;
        return { key: 'antigravity:user:'+user.idx, prompt, answer };
    } catch { return; }
    finally { db?.close(); }
}

export function desktopInput(value: unknown, name: string, home = homedir()) {
    const raw = object(value), catalog = antigravityProjects(home);
    const session = textField(raw,'conversationId','conversation_id','cascadeId','sessionId','session_id');
    if (!session) return;
    const project = catalog.session(session);
    if (!project) return;
    const cwd = project.root || textField(raw,'cwd','workspaceRoot');
    if (!cwd) return;
    const turn = name === 'SessionStart' ? undefined : desktopTurn(session,home);
    const prompt = textField(raw,'submitted_prompt','prompt','userPrompt');
    const nativeId = textField(raw,'turn_id','turnId','prompt_id','promptId');
    // The previous completed turn can still be visible when a new prompt arrives.
    // Never attach an answer from the previous task to a new user submission.
    const current = turn && (!prompt || prompt === turn.prompt) ? turn : undefined;
    const key = nativeId ?? current?.key;
    if (name==='PreInvocation' && (!key || !prompt && !current?.prompt || current?.answer)) return;
    if (name==='Stop' && !key) return;
    // Never pass a desktop SQLite file to the shared JSONL reader.
    return { hookEventName:name, createdAt:raw.createdAt, timestamp:raw.timestamp, chat_time:raw.chat_time ?? object(raw.message).chat_time,
        event_id: key && name+':'+key,
        session_id:session, sessionId:session, cwd, turn_id:key, hook_event_name:name,
        ...(name==='PreInvocation' ? {prompt:prompt ?? current?.prompt} : {}),
        ...(name==='Stop' ? {last_assistant_message:textField(raw,'last_assistant_message','lastAssistantMessage') ?? current?.answer} : {}) };
}
