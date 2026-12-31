import { createHash } from 'node:crypto';
import { validateMcpCall } from '../mcp/tools.ts';
import { SearchIdentity } from './search-identity.ts';
import { searchIdentityMs, type RequestBudget } from '../adapters/_shared/deadline.ts';
import { isCliCommand, isCliSearch } from '../cli/personal.ts';
import { callKey } from '../adapters/_shared/call-key.ts';
import { shellLifetimeMs } from '../adapters/shell-registry.ts';
import type { PluginService } from './service.ts';

const maxPending = 1024;
type CallInput = { agentType?: unknown; sessionId?: unknown; turnId?: unknown; callId?: unknown; args?: unknown };
type Pending = { sessionId: string; turnId: string; signature: string; expiresAt: number; token: string; identityMs?: number };
const isId = (value: unknown): value is string => typeof value === 'string' && !!value.trim() && value.length <= 512;
const digest = (values: unknown[]) => createHash('sha256').update(JSON.stringify(values)).digest('base64url');

function commandSignature(args: unknown) {
    if (Array.isArray(args) && args.every(arg => typeof arg === 'string') && isCliCommand(args)) return digest(args);
}

export function mcpCallSignature(input: unknown) {
    if (!input || typeof input !== 'object') return;
    const {name,args,nonce} = input as Record<string, unknown>;
    if (!isId(nonce) || validateMcpCall(name,args)) return;
    const canonical = JSON.stringify(args, (_key, value) => value && typeof value === 'object' && !Array.isArray(value)
        ? Object.fromEntries(Object.keys(value).sort().map(key=>[key,value[key]])) : value);
    return digest([nonce,name,canonical]);
}

/** Bound pending work independently per host. Replay markers hold no identity or credential. */
class AgentCalls {
    readonly pending = new Map<string, Pending>();
    readonly spent = new Map<string, number>();
    private timer?: NodeJS.Timeout;
    private nextExpiry = Infinity;

    retire(key: string, call: Pending) {
        if (this.pending.get(key) !== call) return;
        call.token = '';
        this.pending.delete(key);
        if (call.expiresAt > Date.now()) this.spent.set(key, call.expiresAt);
    }

    schedule(expiry: number) {
        if (expiry >= this.nextExpiry) return;
        this.nextExpiry = expiry;
        clearTimeout(this.timer);
        this.timer = setTimeout(() => this.sweep(Date.now(), true), Math.max(1, expiry - Date.now())).unref();
    }

    sweep(now: number, timerFired = false) {
        if (!timerFired && now < this.nextExpiry) return;
        this.nextExpiry = Infinity;
        let next = Infinity;
        for (const [key, call] of this.pending) {
            if (call.expiresAt <= now) this.pending.delete(key);
            else next = Math.min(next, call.expiresAt);
        }
        for (const [key, expiry] of this.spent) {
            if (expiry <= now) this.spent.delete(key);
            else next = Math.min(next, expiry);
        }
        this.schedule(next);
    }

    clear() {
        clearTimeout(this.timer);
        this.pending.clear();
        this.spent.clear();
    }
}

export class ShellCalls {
    private readonly agents = new Map<string, AgentCalls>();
    private readonly resolve: PluginService['bindContext'];

    private readonly signature: typeof commandSignature;
    constructor(resolve: PluginService['bindContext'], signature = commandSignature) {
        this.resolve = resolve;
        this.signature = signature;
    }

    clear() {
        for (const pool of this.agents.values()) pool.clear();
        this.agents.clear();
    }

    private identify(input: CallInput) {
        // Older Codex clients omit agentType on the original HTTP endpoints.
        const agentType = input?.agentType === undefined ? 'codex-cli' : input.agentType;
        if (!isId(agentType) || !isId(input?.sessionId) || !isId(input.callId)) return;
        const lifetime = shellLifetimeMs(agentType);
        if (!lifetime) return;
        return { agentType, sessionId: input.sessionId, key: callKey(input.sessionId, input.callId), lifetime };
    }

    async register(input: CallInput, budget?: RequestBudget) {
        const id = this.identify(input), signature = this.signature(input?.args);
        if (!id || !signature || !isId(input.turnId)) return { registered: false };
        const { agentType, key, sessionId, lifetime } = id;
        const pool = this.agents.get(agentType) ?? new AgentCalls();
        this.agents.set(agentType, pool);
        const now = Date.now();
        pool.sweep(now);
        if (pool.pending.has(key) || pool.spent.has(key) || pool.pending.size >= maxPending) return { registered: false };
        const call: Pending = { sessionId, turnId: input.turnId, signature, expiresAt: now + lifetime, token: '' };
        pool.pending.set(key, call);
        pool.schedule(call.expiresAt);
        try {
            const search = agentType === 'codex-cli' && Array.isArray(input.args) && isCliSearch(input.args)
                ? new SearchIdentity(budget) : undefined;
            const bind = () => this.resolve({ agentType, nativeSessionId: sessionId, nativeTurnId: call.turnId }, search);
            const { context } = await (search ? search.wait(bind) : bind());
            if (search) call.identityMs = search.deadlineAt - Date.now();
            if (!context || call.expiresAt <= Date.now() || pool.pending.get(key) !== call) return { registered: false };
            call.token = context;
            return { registered: true };
        } finally {
            if (!call.token) pool.retire(key, call);
        }
    }

    async redeem(input: CallInput, budget?: RequestBudget) {
        const id = this.identify(input);
        if (!id) return { context: '' };
        return this.redeemKey(id.agentType, id.key, input.args, budget);
    }

    async redeemKey(agentType: string, key: string, args: unknown, budget?: RequestBudget) {
        const pool = this.agents.get(agentType), call = pool?.pending.get(key);
        if (!pool || !call?.token || call.expiresAt <= Date.now() || call.signature !== this.signature(args))
            return { context: '' };
        const { sessionId } = call;
        // Claim synchronously. Cancellation during host verification must still win.
        const token = call.token;
        call.token = '';
        try {
            // The redemption header is anchored to CLI start. Exclude approval but charge discovery.
            const search = call.identityMs === undefined ? undefined : new SearchIdentity({
                signal: budget?.signal,
                deadlineAt: budget?.deadlineAt === undefined ? undefined : budget.deadlineAt - searchIdentityMs + call.identityMs,
            }, call.identityMs);
            const bind = () => this.resolve({ agentType, nativeSessionId: sessionId, nativeTurnId: call.turnId, context: token }, search);
            const { context } = await (search ? search.wait(bind) : bind());
            if (pool.pending.get(key) !== call || call.expiresAt <= Date.now() || context !== token) return { context: '' };
            return { context: token, ...(search && budget?.deadlineAt !== undefined && { identityDeadlineAt: search.deadlineAt }) };
        } finally {
            pool.retire(key, call);
        }
    }

    end(input: CallInput) {
        const id = this.identify(input);
        if (id) {
            const pool = this.agents.get(id.agentType), call = pool?.pending.get(id.key);
            if (pool && call) pool.retire(id.key, call);
        }
        return {};
    }

    reconcile(agentType: string, sessionId: string, currentTurn: () => unknown) {
        const pool = this.agents.get(agentType);
        if (!pool?.pending.size) return;
        const active = currentTurn();
        for (const [key, call] of pool.pending)
            if (call.sessionId === sessionId && call.turnId !== active) pool.retire(key, call);
    }
}
