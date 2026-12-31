import { object } from '../adapters/_shared/transcript.ts';
import { failure, ReadFailure } from '../cloud/errors.ts';
import type { PersonalResult } from '../cloud/personal.ts';
import type { CreationContext } from '../storage/create-contexts.ts';
import type { MemoryScope } from '../storage/memory-scopes.ts';
import type { PluginService } from './service.ts';

export function contextScope(service: PluginService, identity: CreationContext) {
    if (service.store.revokedSession(identity.agentType, identity.nativeSessionId)) return;
    return service.store.memory.resolve(identity.agentType, identity.cwd, false, identity.nativeSessionId);
}

export function invalidResponse(message: string): never {
    throw new ReadFailure(failure('INVALID_RESPONSE', message));
}

// Rebinding the same Space must not grant access to an in-flight read.
export function bindingSnapshot(service: PluginService, scope: MemoryScope, targets?: string[]) {
    const revision = service.config.revision;
    const accessRevision = service.spaceAccess.revision;
    const signature = () => JSON.stringify(service.store.rows(
        'SELECT spaceId,boundAt FROM bindings WHERE objectId=? AND connectionId=? ORDER BY spaceId', scope.id, scope.connectionId).filter(row => !targets || targets.includes(String(row.spaceId))));
    const initial = signature();
    function assertBindings() {
        if (revision !== service.config.revision || scope.connectionId !== service.store.connectionId())
            throw new ReadFailure(failure('UNAVAILABLE', 'Cloud connection changed during the request'));
        if (service.spaceAccess.invalidated(accessRevision, targets ?? scope.spaceIds))
            throw new ReadFailure(failure('NOT_BOUND', 'Space authorization changed or is unavailable'));
        if (service.store.directoryIssue(scope.projectId) || service.store.memory.get(scope.id)?.enabledAt !== scope.enabledAt || signature() !== initial)
            throw new ReadFailure(failure('NOT_BOUND', 'Project bindings changed'));
    }
    return assertBindings;
}

export function projectAccess(service: PluginService, scope: MemoryScope, current: () => Promise<CreationContext | undefined>, targets?: string[]) {
    const assertBindings = bindingSnapshot(service, scope, targets);
    async function assertCurrentContext() {
        if (service.spaceAccess.inFlight) await service.spaceAccess.settle();
        const identity = await current();
        if (!identity) throw new ReadFailure(failure('CONTEXT_MISSING', 'The current host identity has expired'));
        assertBindings();
        if (contextScope(service, identity)?.id !== scope.id)
            throw new ReadFailure(failure('NOT_BOUND', 'Project scope changed'));
    }
    async function readOwnedMemory(id: string, cliInput?: Record<string,unknown>) {
        return readDetail(service, id, scope.spaceIds, assertCurrentContext, cliInput);
    }
    return { assertBindings, assertCurrentContext, readOwnedMemory };
}

export async function readDetail(service: PluginService, id: string, spaceIds: string[],
    check: () => void | Promise<void>, cliInput?: Record<string, unknown>) {
    if (service.spaceAccess.inFlight) { await service.spaceAccess.settle(); await check(); }
    const result = await service.personal.execute('show', cliInput ?? { memory_id: id });
    if (service.spaceAccess.inFlight) await service.spaceAccess.settle();
    await check();
    const value = verifyDetail(result, id, spaceIds, !!cliInput);
    return { result, value };
}

function originalId(id: string) {
    try { return decodeURIComponent(id); } catch { return id; }
}

export function isProjectId(id: string) {
    return /^(topic|decision|experience|timeline|episode)_/.test(originalId(id));
}

export function verifyDetail(result: PersonalResult, id: string, spaces: string[], allowPersonal = false) {
    if (!result.ok) throw new ReadFailure({ok:false, status:result.status, data:null,
        error:result.error ?? {message:'Memory lookup failed'}});
    const envelope = object(result.data);
    const value = Object.hasOwn(envelope,'data') ? object(envelope.data) : envelope;
    const original = originalId(id);
    // CLI show also accepts personal IDs. A returned Space always requires verification.
    if (allowPersonal && value.space_id === undefined && !isProjectId(id)
        && (value.id === undefined || value.id === original)
        && (value.memory_id === original || (original.includes('::') && value.id === original))) return value;
    if (value.id !== original) invalidResponse('Cloud returned a missing or mismatched object ID');
    if (typeof value.space_id !== 'string' || !value.space_id.trim())
        throw new ReadFailure(failure('OWNERSHIP_UNVERIFIED', 'Cloud response lacks a valid Space ID'));
    if (!spaces.includes(value.space_id))
        throw new ReadFailure(failure('OUT_OF_SCOPE', 'Object is outside the current project bindings'));
    return value;
}

export function verifyPage(rows: unknown, spaceId: string, topicId?: string): Record<string,unknown>[] {
    if (!Array.isArray(rows)) invalidResponse('Cloud response lacks a memory list');
    for (const item of rows) {
        const row = object(item);
        if (typeof row.id !== 'string' || !row.id.trim() || (row.space_id !== undefined && row.space_id !== spaceId)
            || (topicId !== undefined && row.topic_id !== undefined && row.topic_id !== topicId))
            invalidResponse('Cloud returned an invalid or conflicting memory list');
    }
    return rows;
}
