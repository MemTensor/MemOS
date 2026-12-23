import { randomUUID } from 'node:crypto';
import { mkdir, open, readdir, rename, statfs, unlink, lutimes } from 'node:fs/promises';
import { constants } from 'node:fs';
import { join } from 'node:path';
import { defaultDataDir } from '../../config/config.ts';
import type { AgentEvent } from '../types.ts';
import { captureInstallation } from './installation.ts';
import { filterBindRecords } from './bind-records.ts';
import { stripImages } from './image-content.ts';
import { normalizeTaskTrace } from './task-trace.ts';
import { engineTurn, engineRecords } from '../qwenwork-cn/engine.ts';
import { object, isoTime, readTranscript } from './transcript.ts';

// Independent of the service process. A committed file is a receipt until the database
// acknowledges it. Preserve only the locator, task records and host attribution.
const fields = new Set(['hook_event_name','prompt_id','tool_call_id','hookInvocationId','timestamp','createdAt','transcriptPath',
    'transcript_path','agent_transcript_path','agent_id','agentId','tool_use_id','last_assistant_message',
    'cursor_source_stat','cursor_source','parent_generation_id','root_turn_id','turn_attribution',
    'stop_hook_active','status','stop_reason','reason','turn_id','generation_id','session_id','primeNative','type','uuid','id','sourceOrdinal','sourcePart']);
function locator(raw: unknown) {
    return Object.fromEntries(Object.entries(object(raw)).filter(([key])=>fields.has(key)));
}
function receipt(event: AgentEvent, start: string) {
    const { userInput: _query, deadlineAt: _deadline, records, raw, ...identity } = event;
    // QwenWork ownership is proved by the engine UUID chain before normalization.
    // A file locator retains that proof without copying the transcript into every receipt.
    const qwen = event.agentType==='qwenwork-cn';
    const path = object(raw).transcript_path ?? object(raw).transcriptPath;
    const locatorOnly = qwen && typeof path==='string' && !!path;
    const engine = qwen && engineTurn(raw);
    const inputs = locatorOnly ? [] : engine ? engineRecords(event) : records;
    const tasks = inputs?.flatMap(input => {
        const record = normalizeTaskTrace(event.agentType,input);
        if (!record?.message) return [];
        const time = isoTime(object(input.raw).createdAt) ?? isoTime(record.message.chat_time);
        if (time && time < start) return [];
        return [record];
    });
    return stripImages({ ...identity, raw: { ...locator(raw), ...(locatorOnly ? {readNative:true} : {}),
        ...(engine && !locatorOnly && tasks?.length ? {engineResolved:true} : {}),createdAt: isoTime(object(raw).createdAt) ?? new Date().toISOString() }, records: tasks && filterBindRecords(tasks) });
}

export async function stageCapture(event: AgentEvent, directory = defaultDataDir(), home?: string) {
    if (event.event === 'session-start' || event.event==='trace-available' && !event.records?.length && !event.raw || event.agentType==='codex-cli' || process.env.MEMOS_PM_URL && !home) return;
    const start = captureInstallation(event.agentType,home)?.installedAt;
    if (!start) return;
    const dir = join(directory,'capture-inbox');
    const path = join(dir,Date.now()+'-'+process.hrtime.bigint()+'-'+randomUUID()+'.json');
    try {
        const payload = JSON.stringify({ start, event: receipt(event,start) });
        await mkdir(dir,{recursive:true, mode:0o700});
        const disk = await statfs(dir);
        if (disk.bavail * disk.bsize < Buffer.byteLength(payload) + 512*1024*1024) throw new Error('storage full');
        const file = await open(path+'.tmp','wx',0o600);
        try { await file.writeFile(payload); await file.sync(); } finally { await file.close(); }
        await rename(path+'.tmp',path);
        return async () => { await unlink(path).catch(()=>{}); };
    } catch {
        await unlink(path+'.tmp').catch(()=>{});
        process.stderr.write('[memos-project-memory] CAPTURE_INBOX_UNAVAILABLE\n');
    }
}

export async function recoverCaptures(directory: string, home: string | undefined,
    commit: (event: AgentEvent) => Promise<boolean>, report: (error: unknown) => void, now = Date.now()) {
    const dir = join(directory,'capture-inbox');
    const names = await readdir(dir).catch(error => { if (error.code !== 'ENOENT') report(error); return []; });
    let count = 0;
    for (const name of names.sort()) {
        if (!/^\d+-\d+-[a-f0-9-]+\.json(?:\.tmp|\.disconnected)?$/.test(name)) continue;
        const path = join(dir,name);
        try {
            const age = now - Number(name.split('-')[0]);
            if (age > (name.endsWith('.tmp') ? 3600000 : 7*86400000)) {
                if (name.endsWith('.json')) report(new Error('CAPTURE_RECEIPT_EXPIRED'));
                await unlink(path);
                continue;
            }
            if (!name.endsWith('.json')) continue;
            const file = await open(path,constants.O_RDONLY | constants.O_NOFOLLOW);
            let body: string;
            try {
                const stat = await file.stat();
                if (!stat.isFile() || now-stat.mtimeMs < 30_000) continue;
                if (++count > 64) break;
                body = await file.readFile('utf8');
            } finally { await file.close(); }
            const {start,event} = JSON.parse(body) as {start:string;event:AgentEvent};
            const installation = captureInstallation(event.agentType,home);
            if (!installation) {
                await lutimes(path,new Date(),new Date());
                continue;
            }
            if (installation.installedAt !== start) {
                // A receipt from a disconnected installation must never reach a new account.
                await rename(path,path+'.disconnected');
                report(new Error('CAPTURE_PREVIOUS_INSTALLATION '+event.agentType));
                continue;
            }
            const raw = object(event.raw);
            if (event.agentType==='qwenwork-cn' && raw.readNative) {
                const path = String(raw.transcript_path ?? raw.transcriptPath);
                if (event.event!=='turn-start' || !engineTurn(raw)) {
                    event.records=await readTranscript(path,event.agentType+':'+event.nativeSessionId);
                    if (!event.records.length || event.records.some(r=>object(r.raw).sessionId!==event.nativeSessionId))
                        throw new Error('CAPTURE_NATIVE_NOT_READY');
                }
            }
            if (await commit(event)) await unlink(path);
            else await lutimes(path,new Date(),new Date());
        } catch (error) {
            if ((error as NodeJS.ErrnoException).code === 'ENOENT') continue;
            report(error);
            await lutimes(path,new Date(),new Date()).catch(()=>{});
        }
    }
}
