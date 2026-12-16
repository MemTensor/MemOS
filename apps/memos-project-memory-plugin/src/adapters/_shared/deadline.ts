import { AsyncLocalStorage } from 'node:async_hooks';

export const submitHookTimeoutSeconds = 20;
// Leave time for process startup, output serialization and the host reading stdout.
export const contextWorkMs = 18_000;
export interface RequestBudget { deadlineAt?: number; signal?: AbortSignal }
const budgets = new AsyncLocalStorage<RequestBudget>();
export const currentBudget = (): RequestBudget => budgets.getStore() ?? {};

export function throwIfExpired(deadlineAt?: number): void {
  if (deadlineAt !== undefined && (!Number.isFinite(deadlineAt) || Date.now() >= deadlineAt))
    throw new DOMException('Project memory context preparation timed out', 'TimeoutError');
}

export function budgetSignal(timeoutMs: number, budget: RequestBudget = {}, lifetime?: AbortSignal): AbortSignal {
  throwIfExpired(budget.deadlineAt);
  const remaining = budget.deadlineAt === undefined ? timeoutMs : Math.min(timeoutMs, budget.deadlineAt - Date.now());
  return AbortSignal.any([AbortSignal.timeout(Math.max(1, Math.ceil(remaining))),
    ...(budget.signal ? [budget.signal] : []), ...(lifetime ? [lifetime] : [])]);
}

/** Bound waiting as well as network I/O; callers must check again before late output. */
export async function withDeadline<T>(deadlineAt: number | undefined, operation: () => Promise<T>): Promise<T> {
  throwIfExpired(deadlineAt);
  if (deadlineAt === undefined) return operation();
  return budgets.run({ ...currentBudget(), deadlineAt }, () => new Promise<T>((resolve, reject) => {
    // A timer may fire a millisecond before the wall clock used by the late-output guard.
    const expire = () => {
      const remaining = deadlineAt - Date.now();
      if (remaining > 0) timer = setTimeout(expire, Math.ceil(remaining));
      else reject(new DOMException('Project memory context preparation timed out', 'TimeoutError'));
    };
    let timer = setTimeout(expire, Math.max(1, deadlineAt - Date.now()));
    Promise.resolve().then(operation).then(
      value => { clearTimeout(timer); try { throwIfExpired(deadlineAt); resolve(value); } catch (error) { reject(error); } },
      error => { clearTimeout(timer); reject(error); },
    );
  }));
}
