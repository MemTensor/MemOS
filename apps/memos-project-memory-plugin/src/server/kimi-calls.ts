import { createHash } from 'node:crypto';
import { setTimeout as delay } from 'node:timers/promises';
import { isAbsolute, resolve } from 'node:path';
import { kimiTranscript } from '../adapters/kimi-code/capture.ts';
import { literalMemosArgs } from '../adapters/_shared/shell-command.ts';
import { object } from '../adapters/_shared/transcript.ts';
import { mcpCallSignature } from './shell-calls.ts';
import type { PluginService } from './service.ts';

const prefix = 'mcp__memos__';
const id = (v: unknown): v is string => typeof v === 'string' && !!v.trim() && v.length <= 512;
const digest = (args: unknown[]) => createHash('sha256').update(JSON.stringify(args)).digest('hex');
const mcp = (name:unknown,args:unknown) => mcpCallSignature({name,args,nonce:'kimi-code'});
async function signature(name: unknown, args: unknown) {
  if (typeof name !== 'string') return;
  if (name.startsWith(prefix)) return mcp(name.slice(prefix.length),args);
  const tool = object(args);
  if (name !== 'Bash' || typeof tool.command !== 'string' || tool.run_in_background) return;
  const argv = await literalMemosArgs(tool.command);
  return argv && digest(argv);
}

type Pending = {owner:string;sessionId:string;callId:string;cwd:string;turn:string;signature:string;expires:number};
type Input = Record<string,unknown>;

// Kimi neither rewrites PreToolUse arguments nor sends per-call MCP metadata.
// PreToolUse runs before tool.call is recorded. Require independent wire proof
// at execution, and never choose among indistinguishable concurrent requests.
export class KimiCalls {
  private pending = new Map<string,Pending>();
  private service: PluginService;
  private env: NodeJS.ProcessEnv;

  constructor(service: PluginService, home?: string) {
    this.service = service;
    this.env = home ? {HOME:home} : process.env;
  }
  clear() { this.pending.clear(); }
  private sweep() {
    for (const [key,p] of this.pending) if (p.expires <= Date.now()) this.pending.delete(key);
  }
  end({owner,sessionId,callId}:Input) {
    this.pending.delete(JSON.stringify([owner,sessionId,callId]));
    return {};
  }
  reconcile(session:string, turn:unknown) {
    for (const [key,p] of this.pending) if (p.sessionId===session && p.turn!==turn) this.pending.delete(key);
  }
  async register({owner,sessionId,callId,cwd,name,args}:Input) {
    const denied = {registered:false};
    if (!id(owner) || !id(sessionId) || !id(callId) || typeof cwd!=='string' || !isAbsolute(cwd)) return denied;
    const sig = await signature(name,args);
    if (!sig) return denied;
    const reader = await kimiTranscript(sessionId,cwd,this.env);
    const turn = reader?.activeKey;
    if (!turn || reader?.pendingCall(callId)) return denied;
    const row = this.service.store.row('SELECT cwd FROM create_contexts WHERE agentType=? AND nativeSessionId=? AND nativeTurnId=? AND current=1 AND endedAt IS NULL','kimi-code',sessionId,turn);
    if (row?.cwd !== resolve(cwd)) return denied;
    this.sweep();
    const key = JSON.stringify([owner,sessionId,callId]);
    if (this.pending.size>=1024 || this.pending.has(key)) return denied;
    this.pending.set(key,{owner,sessionId,callId,cwd,turn,signature:sig,expires:Date.now()+60_000});
    return {registered:true};
  }

  async redeem(input:Input) {
    const {owner,sessionId,name,args} = input;
    const missing = {context:''};
    const cli = name===undefined;
    if (!id(owner) || (cli ? !id(sessionId) || !Array.isArray(args) : sessionId!==undefined)) return missing;
    const sig = cli ? digest(args as unknown[]) : mcp(name,args);
    if (!sig) return missing;
    this.sweep();
    const matches = [...this.pending].filter(([,p])=>p.owner===owner && p.signature===sig && (!cli || p.sessionId===sessionId));
    if (matches.length!==1) {
      for (const [key] of matches) this.pending.delete(key);
      return missing;
    }
    const [key,p] = matches[0]!;
    // Reserve synchronously before filesystem I/O. PostToolUse or a new
    // submission can still revoke the reservation while verification is running.
    p.signature = '';
    try {
      for (let attempt=0;attempt<5;attempt++) {
        const reader = await kimiTranscript(p.sessionId,p.cwd,this.env);
        if (reader?.activeKey!==p.turn || this.pending.get(key)!==p) return missing;
        const call = reader.pendingCall(p.callId);
        if (!call) { await delay(20); continue; }
        if (await signature(call.name,call.args)!==sig) return missing;
        const identity = {agentType:'kimi-code',nativeSessionId:p.sessionId,nativeTurnId:p.turn};
        const result = await (cli ? this.service.bindContext(identity) : this.service.bindMcpContext(identity));
        return this.pending.get(key)===p && p.expires>Date.now() ? result : missing;
      }
      return missing;
    } finally {
      if (this.pending.get(key)===p) this.pending.delete(key);
    }
  }
}
