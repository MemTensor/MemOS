import { codexReceiptFields } from '../codex-cli/messages.ts';
import { primeReceiptFields } from '../prime-agent/messages.ts';
import { copilotReceiptFields } from '../copilot-cli/capture.ts';
import { cursorReceiptFields } from '../cursor-cli/source.ts';
import { awaitingNative } from './hook-messages.ts';
import { randomUUID } from 'node:crypto';
import { lstat, mkdir, open, readdir, rename, statfs, unlink, lutimes } from 'node:fs/promises';
import { constants } from 'node:fs';
import { join } from 'node:path';
import { defaultDataDir } from '../../config/config.ts';
import type { AgentEvent } from '../types.ts';
import { captureInstallation } from './installation.ts';
import { filterBindRecords } from './bind-records.ts';
import { stripImages } from './image-content.ts';
import { normalizeTaskTrace } from './task-trace.ts';
import { retainCodeBuddyProgress } from '../codebuddy-cli/hooks.ts';
import { qwenWorkReceipt, restoreQwenWorkReceipt } from '../qwenwork-cn/capture.ts';
import { object, isoTime } from './transcript.ts';

// Independent of the service process. A committed file is a receipt until the database
// acknowledges it. Preserve only the locator, task records and host attribution.
const fields = new Set(['hook_event_name','prompt_id','promptId','message_id','tool_call_id','timestamp','createdAt','transcriptPath',
    'transcript_path','agent_transcript_path','agent_id','agentId','tool_use_id','last_assistant_message','lastAssistantMessage',
    'stop_hook_active','status','stop_reason','reason','turn_id','generation_id','session_id','type','uuid','id','sourceOrdinal','sourcePart']);
function locator(event:AgentEvent) {
    const extra=event.agentType==='cursor-cli'?cursorReceiptFields
        :event.agentType==='copilot-cli'?copilotReceiptFields
        :event.agentType==='prime-agent'?primeReceiptFields
        :event.agentType==='codex-cli'?codexReceiptFields:undefined;
    return Object.fromEntries(Object.entries(object(event.raw)).filter(([key])=>fields.has(key)||extra?.includes(key)));
}
function receipt(event: AgentEvent, start: string) {
    const { userInput: _query, deadlineAt: _deadline, records, raw, ...identity } = event;
    const source = event.agentType==='qwenwork-cn' ? qwenWorkReceipt(event) : {records};
    const tasks = source.records?.flatMap(input => {
        const record = normalizeTaskTrace(event.agentType,input);
        if (!record?.message) return [];
        const time = isoTime(object(input.raw).createdAt) ?? isoTime(record.message.chat_time);
        if (time && time < start) return [];
        if (event.agentType==='codebuddy-cli') retainCodeBuddyProgress(input,record);
        return [record];
    });
    return stripImages({ ...identity, raw: { ...locator(event), ...source.raw, createdAt: isoTime(object(raw).createdAt) ?? new Date().toISOString() }, records: tasks && filterBindRecords(tasks) });
}

async function checkInbox(dir: string) {
    const info = await lstat(dir);
    if (!info.isDirectory() || (process.getuid && info.uid !== process.getuid()))
        throw new Error('CAPTURE_INBOX_UNAVAILABLE');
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
        await checkInbox(dir);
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

export type CaptureInboxSnapshot = { count: number; oldestAt?: number; sampledAt: number };

export async function recoverCaptures(directory: string, home: string | undefined,
    commit: (event: AgentEvent) => Promise<boolean>, report: (error: unknown) => void, now = Date.now()) {
    const dir = join(directory,'capture-inbox');
    const names = await checkInbox(dir).then(() => readdir(dir)).catch(error => {
        if (error.code === 'ENOENT') return [];
        report(error);
    });
    if (!names) return;
    // Count candidates at discovery, before the replay budget or a concurrent ACK can change the picture.
    const snapshot: CaptureInboxSnapshot = { count: 0, sampledAt: now };
    const receiptName = /^\d+-\d+-[a-f0-9-]+\.json(?:\.tmp|\.disconnected)?$/;
    for (const name of names) {
        if (!name.endsWith('.json') || !receiptName.test(name)) continue;
        const createdAt = Number(name.slice(0, name.indexOf('-')));
        snapshot.count++;
        if (snapshot.oldestAt === undefined || createdAt < snapshot.oldestAt) snapshot.oldestAt = createdAt;
    }
    let count = 0, missingNative = 0;
    for (const name of names.sort()) {
        if (!receiptName.test(name)) continue;
        const path = join(dir,name);
        try {
            const age = now - Number(name.split('-')[0]);
            if (age > (name.endsWith('.tmp') ? 3600000 : 7*86400000)) {
                if (name.endsWith('.json')) report(new Error('CAPTURE_RECEIPT_EXPIRED'));
                await unlink(path);
                continue;
            }
            if (!name.endsWith('.json')) continue;
            // A FIFO blocks in open() before fstat can reject it. Check both sides of open.
            const info = await lstat(path);
            if (!info.isFile() || info.nlink !== 1 || (process.getuid && info.uid !== process.getuid())) continue;
            const file = await open(path,constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
            let body: string;
            try {
                const stat = await file.stat();
                if (!stat.isFile() || stat.dev !== info.dev || stat.ino !== info.ino || stat.nlink !== 1
                    || stat.uid !== info.uid || now-stat.mtimeMs < 30_000) continue;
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
            if (event.agentType==='qwenwork-cn' && !await restoreQwenWorkReceipt(event)) {
                await lutimes(path,new Date(),new Date());
                missingNative++;
                continue;
            }
            if (awaitingNative(event)) {
                const { refreshNativeTurn } = await import('./hook-transcript.ts');
                if (!await refreshNativeTurn(event,home)) {
                    await lutimes(path,new Date(),new Date());
                    continue;
                }
            }
            if (await commit(event)) await unlink(path);
            else await lutimes(path,new Date(),new Date());
        } catch (error) {
            if ((error as NodeJS.ErrnoException).code === 'ENOENT') continue;
            await lutimes(path,new Date(),new Date()).catch(()=>{});
            report(error);
        }
    }
    if (missingNative) report(new Error('CAPTURE_NATIVE_MISSING qwenwork-cn count='+missingNative));
    return snapshot;
}
