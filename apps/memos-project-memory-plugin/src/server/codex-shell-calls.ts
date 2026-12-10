import { createHash } from 'node:crypto';
import { isCliCommand } from '../cli/personal.ts';
import type { PluginService } from './service.ts';

const lifetimeMs = 60_000;
const maxCalls = 1024;
type CallInput = { sessionId?: unknown; turnId?: unknown; callId?: unknown; args?: unknown };
type Call = { turnId: string; signature: string; expiresAt: number; token: string; ended: boolean };
const isId = (value: unknown): value is string => typeof value === 'string' && !!value.trim() && value.length <= 512;

function callKey(input: CallInput) {
    if (isId(input?.sessionId) && isId(input.callId)) return JSON.stringify([input.sessionId, input.callId]);
}

function commandSignature(args: unknown) {
    if (!Array.isArray(args) || !args.every(arg => typeof arg === 'string') || !isCliCommand(args)) return;
    return createHash('sha256').update(JSON.stringify(args)).digest('hex');
}

/** A Codex hook admits one literal CLI command. Keep spent entries until expiry so a
 * repeated hook cannot rearm them or transfer their call ID to a newer turn. */
export class CodexShellCalls {
    private readonly calls = new Map<string, Call>();
    private readonly resolve: PluginService['bindContext'];

    constructor(resolve: PluginService['bindContext']) { this.resolve = resolve; }

    clear() { this.calls.clear(); }

    async register(input: CallInput) {
        const key = callKey(input), signature = commandSignature(input?.args);
        if (!key || !signature || !isId(input.turnId)) return { registered: false };
        const now = Date.now();
        for (const [id, call] of this.calls) {
            if (call.expiresAt > now) break;
            this.calls.delete(id);
        }
        if (this.calls.has(key) || this.calls.size >= maxCalls) return { registered: false };
        const call: Call = { turnId: input.turnId, signature, expiresAt: now + lifetimeMs, token: '', ended: false };
        this.calls.set(key, call);
        const { context } = await this.resolve({ agentType: 'codex-cli', nativeSessionId: input.sessionId, nativeTurnId: call.turnId });
        if (call.ended || call.expiresAt <= Date.now() || this.calls.get(key) !== call) return { registered: false };
        call.token = context;
        return { registered: !!context };
    }

    async redeem(input: CallInput) {
        const key = callKey(input), call = key && this.calls.get(key);
        if (!call || !call.token || call.ended || call.expiresAt <= Date.now() || call.signature !== commandSignature(input.args))
            return { context: '' };
        const token = call.token;
        // Claim before asynchronous rollout verification so concurrent processes cannot both redeem it.
        call.token = '';
        const { context } = await this.resolve({ agentType: 'codex-cli', nativeSessionId: input.sessionId, nativeTurnId: call.turnId, context: token });
        return { context: !call.ended && call.expiresAt > Date.now() && this.calls.get(key) === call && context === token ? token : '' };
    }

    end(input: CallInput) {
        const key = callKey(input), call = key && this.calls.get(key);
        if (call) { call.ended = true; call.token = ''; }
        return {};
    }
}
