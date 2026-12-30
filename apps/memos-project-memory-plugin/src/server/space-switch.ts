import { randomUUID } from 'node:crypto';
import { failure, operationFailure } from '../cloud/errors.ts';
import type { PersonalResult } from '../cloud/personal.ts';
import { UserIdConfirmationRequired } from '../config/config.ts';
import type { CreationContext } from '../storage/create-contexts.ts';
import type { MemoryScope } from '../storage/memory-scopes.ts';
import { contextScope } from './memory-access.ts';
import { readSpaceInventory, readSpaceOverview } from './memory-browser.ts';
import type { PluginService } from './service.ts';

type Candidate = Awaited<ReturnType<typeof readSpaceOverview>> & { offerUserIdChange: boolean };
type Plan = {
    scopeId: string;
    sessionId: string;
    revision: number;
    bindings: string;
    expiresAt: number;
    candidates: Map<string, Candidate>;
};
const previewLimit = 4;

export class SpaceSwitch {
    private readonly service: PluginService;
    private readonly plans = new Map<string, Plan>();

    constructor(service: PluginService) { this.service = service; }

    private bindingVersion(scopeId: string) {
        const store = this.service.store;
        const ids = [scopeId, ...store.directoryBindings.peers(scopeId)];
        return JSON.stringify(store.rows(`SELECT objectId,spaceId,boundAt FROM bindings
            WHERE objectId IN (SELECT value FROM json_each(?)) AND spaceId IS NOT NULL ORDER BY objectId,spaceId`, JSON.stringify(ids)));
    }

    async run(input: Record<string, unknown>, hostContext: unknown): Promise<PersonalResult> {
        const applying = typeof input?.confirmationToken === 'string' && !!input.confirmationToken.trim();
        const keys = applying ? ['confirmationToken', 'to', 'from', 'userId'] : ['target'];
        if (!input || typeof input !== 'object' || Object.entries(input).some(([key, value]) =>
            !keys.includes(key) || typeof value !== 'string' || !value.trim()) || applying && !input.to)
            return failure('INVALID_INPUT', 'Use a Space name or ID for a preview, or confirm a preview with a target Space ID');
        try {
            const context = await this.service.projectContext(hostContext);
            if (!context) return failure('CONTEXT_MISSING', 'The originating project session is unavailable');
            const scope = contextScope(this.service, context);
            if (!scope?.spaceIds.length || !this.service.store.matchesConnection(scope.connectionId))
                return failure('NOT_BOUND', 'The current directory has no Space binding to replace');
            return applying
                ? await this.apply(input as { confirmationToken: string; to: string; from?: string; userId?: string }, context, scope)
                : await this.preview((input.target as string | undefined)?.trim(), context, scope);
        } catch (error) {
            return operationFailure(error, this.service.error(error));
        }
    }

    private async preview(target: string | undefined, context: CreationContext, scope: MemoryScope): Promise<PersonalResult> {
        const service = this.service, revision = service.config.revision;
        const bindings = this.bindingVersion(scope.id);
        const currentSpaces = service.store.spaces(scope.id);
        const { spaces, denied } = await readSpaceInventory(service);
        if (target && denied.has(target)) return failure('FORBIDDEN', 'The target Space is not accessible');
        const matching = [...spaces].filter(([id, name]) => !service.spaceAccess.blocked(id)
            && (target ? (spaces.has(target) ? target === id : name === target) : !scope.spaceIds.includes(id)));
        if (!matching.length) return failure('NOT_FOUND', 'No accessible target Space matches this request');
        const accessRevision = service.spaceAccess.revision;
        const signal = AbortSignal.timeout(8000);
        const results = await Promise.all(matching.slice(0, previewLimit).map(async ([spaceId, name]) => {
            try {
                const overview = await readSpaceOverview(service, spaceId, name, revision, 3, signal);
                return { ...overview, offerUserIdChange: service.config.value.userId === 'memos-cli'
                    && !overview.boundOnThisDevice && overview.topicCount > 0 };
            } catch (error) {
                return { spaceId, name, previewError: service.error(error) };
            }
        }));
        const current = await service.projectContext(context.token);
        if (!current || contextScope(service, current)?.id !== scope.id)
            return failure('CONTEXT_MISSING', 'The originating project session is unavailable');
        if (revision !== service.config.revision || bindings !== this.bindingVersion(scope.id))
            return failure('STALE_PREVIEW', 'The configuration or project bindings changed. Preview the switch again.');
        const candidates = new Map(results.flatMap(candidate => 'offerUserIdChange' in candidate
            ? [[candidate.spaceId, candidate as Candidate] as const] : []));
        if (!candidates.size) return failure('UNAVAILABLE', 'Could not read the background or Topics for the candidate Spaces');
        if (service.spaceAccess.invalidated(accessRevision, [...candidates.keys()]))
            return failure('FORBIDDEN', 'Space access changed. Preview the switch again.');
        const confirmationToken = randomUUID();
        const now = Date.now();
        for (const [token, plan] of this.plans) if (plan.expiresAt <= now) this.plans.delete(token);
        if (this.plans.size >= 32) this.plans.delete(this.plans.keys().next().value!);
        this.plans.set(confirmationToken, { scopeId: scope.id, sessionId: context.nativeSessionId, revision,
            bindings, expiresAt: now + 10 * 60_000, candidates });
        return { ok: true, status: 'SWITCH_PREVIEW', error: null, data: {
            project: scope.name, root: scope.root, currentSpaces, candidates: results,
            moreCandidates: matching.length - results.length, confirmationToken, currentUserId: service.config.value.userId,
            userIdChangeWarning: 'Personal memories under the old ID cannot be retrieved with the new ID. Switch back to retrieve them again.',
            historyBackfill: { lookback: service.config.value.historyLookback, turnLimit: service.config.value.historyTurnLimit },
        } };
    }

    private async apply(input: { confirmationToken: string; to: string; from?: string; userId?: string }, context: CreationContext, scope: MemoryScope): Promise<PersonalResult> {
        const service = this.service;
        const plan = this.plans.get(input.confirmationToken);
        if (!plan || plan.expiresAt <= Date.now() || plan.scopeId !== scope.id || plan.sessionId !== context.nativeSessionId
            || plan.revision !== service.config.revision || plan.bindings !== this.bindingVersion(scope.id))
            return failure('STALE_PREVIEW', 'The switch preview is no longer current. Preview the switch again.');
        const target = plan.candidates.get(input.to);
        const from = input.from ?? (scope.spaceIds.length === 1 ? scope.spaceIds[0] : undefined);
        if (!target || !from || !scope.spaceIds.includes(from) || from === target.spaceId)
            return failure('INVALID_INPUT', 'Select a previewed target and an existing Space to replace');
        if (input.userId !== undefined && (!target.offerUserIdChange || !/^[A-Za-z0-9_-]{1,20}$/.test(input.userId)))
            return failure('INVALID_INPUT', 'Choose an eligible user ID with 1-20 letters, digits, hyphens or underscores');

        await service.spaceAccess.require(target.spaceId);
        const current = await service.projectContext(context.token);
        if (!current || contextScope(service, current)?.id !== scope.id)
            return failure('CONTEXT_MISSING', 'The originating project session is unavailable');
        if (this.plans.get(input.confirmationToken) !== plan || plan.expiresAt <= Date.now()
            || plan.revision !== service.config.revision || plan.bindings !== this.bindingVersion(scope.id)
            || !service.spaceAccess.allowed(target.spaceId))
            return failure('STALE_PREVIEW', 'The bindings, configuration or target access changed. Preview the switch again.');

        const result = service.replaceSpace(scope.id, from, target.spaceId, target.name);
        this.plans.delete(input.confirmationToken);
        let userIdError: string | null = null;
        if (input.userId && input.userId !== service.config.value.userId) {
            try {
                // The switch preview already carries the user-ID warning; use the same confirmation gate as settings.
                try { service.configure({ userId: input.userId }); }
                catch (error) {
                    if (!(error instanceof UserIdConfirmationRequired)) throw error;
                    service.configure({ userId: input.userId, confirmUserIdChange: error.change.confirmationToken });
                }
            } catch (error) { userIdError = service.error(error); }
        }
        return { ok: true, status: 'SWITCHED', error: null, data: {
            ...result, root: scope.root, fromSpaceId: from, spaceId: target.spaceId,
            userId: service.config.value.userId, userIdError,
        } };
    }
}
