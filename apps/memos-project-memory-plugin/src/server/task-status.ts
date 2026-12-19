import { failure, operationFailure } from '../cloud/errors.ts';
import type { PersonalResult } from '../cloud/personal.ts';
import type { MemoryScope } from '../storage/memory-scopes.ts';
import type { PluginService } from './service.ts';

export async function taskStatus(service: PluginService, input: Record<string, unknown>,
    scope?: MemoryScope, assertBindings?: () => void): Promise<PersonalResult> {
    const task_id = input.task_id;
    if (typeof task_id !== 'string' || !task_id.trim() || Object.keys(input).length !== 1)
        return failure('INVALID_INPUT', 'Provide a valid task_id');

    // Explicit CLI and MCP submissions share a ledger. Automatic uploads have their own receipts.
    const receipts = service.store.rows(`SELECT scopeId,connectionId,spaceId FROM mcp_submissions
        WHERE taskId=? AND status='accepted'
        UNION SELECT b.objectId,d.connectionId,d.spaceId FROM batch_deliveries d
        JOIN batches b ON b.id=d.batchId WHERE d.taskId=?`, task_id, task_id);
    if (!scope?.spaceIds.length || !assertBindings) {
        if (receipts.length) return failure('NOT_BOUND', 'No usable project Space binding');
        return service.personal.execute('status', input);
    }
    const owned = receipts.filter(row => row.scopeId === scope.id && row.connectionId === scope.connectionId);
    const spaceId = owned[0]?.spaceId;
    if (owned.length !== 1 || typeof spaceId !== 'string' || !scope.spaceIds.includes(spaceId))
        return failure('OUT_OF_SCOPE', 'Task ownership could not be verified');

    const receipt = { task_id, space_id: spaceId, accepted: true };
    // Keep verified receipts on lookup errors without inventing a successful cloud code.
    const unknownReceipt = { data: { ...receipt, status: 'unknown' } };
    try {
        assertBindings();
        let response;
        try {
            response = await service.cloud.taskStatus(task_id);
        } catch (error) {
            assertBindings();
            return { ...operationFailure(error, service.error(error)), data: unknownReceipt };
        }
        assertBindings();
        const { data } = response;
        if (data.space_id !== undefined && data.space_id !== spaceId)
            return { ...failure('INVALID_RESPONSE', 'Task Space does not match the receipt'), data: unknownReceipt };
        return { ok: true, status: data.status === 'failed' ? 'TASK_FAILED' : 'SUCCESS',
            data: { ...response, data: { ...data, ...receipt } }, error: null };
    } catch (error) {
        return operationFailure(error, service.error(error));
    }
}
