import { execFile } from 'node:child_process';
import { basename } from 'node:path';
import { promisify } from 'node:util';
import { serviceRequest } from '../_shared/client.ts';
import { object, textField } from '../_shared/transcript.ts';
import { routingEnvironmentKeys } from '../_shared/host-session.ts';
import { missingShellContextMessage } from '../_shared/shell-command.ts';
import { nativeMemos } from '../_shared/native-memos-tool.ts';
import type { CliResult } from '../../cli/run.ts';

const execute = promisify(execFile);
// Hook commands, Bash and the stdio server are siblings (sometimes behind a shell).
// A PID alone can be reused. Never associate clients by cwd or by most recent session.
async function kimiOwner() {
  let pid = process.ppid;
  for (let depth=0; pid>1 && depth<4; depth++) {
    let parent: number, name: string, started: string;
    if (process.platform === 'win32') {
      const {stdout} = await execute('powershell.exe',['-NoProfile','-NonInteractive','-Command',
        'Get-CimInstance Win32_Process -Filter "ProcessId='+pid+'" | Select-Object ParentProcessId,Name,CreationDate | ConvertTo-Json -Compress'],{timeout:2000});
      const row = JSON.parse(stdout);
      parent = Number(row.ParentProcessId); name = row.Name; started = row.CreationDate;
    } else {
      const {stdout} = await execute('/bin/ps',['-p',String(pid),'-o','ppid=,lstart=,comm='],{timeout:1500,env:{LC_ALL:'C'}});
      const match = stdout.trim().match(/^(\d+)\s+(\S+\s+\S+\s+\d+\s+\S+\s+\d+)\s+(.+)$/);
      if (!match) return;
      parent = Number(match[1]); started = match[2]!; name = basename(match[3]!);
    }
    if (!started) return;
    if (!/^(?:sh|bash|zsh|dash|fish|ksh|cmd|powershell|pwsh)(?:\.exe)?$/i.test(name)) return pid+':'+started;
    pid = parent;
  }
}

export async function kimiToolHook(name: string, input: unknown) {
  const raw = object(input), tool = textField(raw,'tool_name'), args = object(raw.tool_input);
  const sessionId = textField(raw,'session_id'), callId = textField(raw,'tool_call_id');
  if (!sessionId || !callId || !tool || raw.agent_id && raw.agent_id !== 'main' || raw.subagent_id ||
      raw.parent_tool_call_id || raw.tool_input_truncated || raw.sessionId && raw.sessionId !== sessionId) return;
  if (tool === 'Bash' ? typeof args.command !== 'string' || !/\bmemos[ \t]/.test(args.command) || args.run_in_background
      : !tool.startsWith('mcp__memos__')) return;
  const owner = await kimiOwner();
  if (!owner) return;
  const call = {owner,sessionId,callId};
  if (name !== 'PreToolUse') return serviceRequest('/api/kimi-call/end',call).then(()=>undefined);
  await serviceRequest('/api/kimi-call/register',{...call,cwd:raw.cwd,name:tool,args});
}

export async function kimiShellCommand(args: string[], env: NodeJS.ProcessEnv): Promise<CliResult | undefined> {
  const sessionId = env.KIMI_CODE_SESSION_ID;
  if (sessionId === undefined) return;
  const fail = (): CliResult => ({ok:false,status:'CONTEXT_MISSING',data:null,error:{message:missingShellContextMessage}});
  if (!sessionId.trim() || routingEnvironmentKeys.some(key=>key!=='KIMI_CODE_SESSION_ID' && env[key]!==undefined)) return fail();
  try {
    const owner = await kimiOwner();
    if (!owner) return fail();
    const {context} = await serviceRequest('/api/kimi-call/redeem',{owner,sessionId,args});
    return context ? nativeMemos(args,context,undefined,'shell') : fail();
  } catch { return fail(); }
}

export function kimiMcpRequest(input: unknown) {
  const message=object(input), params=object(message.params);
  if (message.method!=='tools/call') return;
  return {input,context:async()=>{
    const meta=params._meta;
    if (meta!==undefined && (object(meta)!==meta || Object.keys(meta).some(k=>k!=='progressToken'))) return '';
    const owner=await kimiOwner();
    if (!owner) return '';
    const result=await serviceRequest('/api/kimi-call/redeem',{owner,name:params.name,args:params.arguments??{}});
    return textField(object(result),'context')??'';
  }};
}
