const cloudStatuses = ['NOT_FOUND', 'UNAUTHENTICATED', 'FORBIDDEN', 'RATE_LIMITED', 'CLOUD_ERROR',
    'INVALID_RESPONSE', 'UNAVAILABLE', 'UNCERTAIN'] as const;
export type CloudStatus = typeof cloudStatuses[number];
export function isCloudStatus(status: string): status is CloudStatus {
    return cloudStatuses.some(value => value === status);
}

export interface ErrorDetail {
    message: string;
    code?: string;
    httpStatus?: number;
    businessCode?: number | string;
}

export interface Failure {
    ok: false;
    status: string;
    data: null;
    error: ErrorDetail;
}

export function failure(status: string, message: string): Failure {
    return { ok: false, status, data: null, error: { message } };
}

// Carry an already classified failure through intermediate validation and pagination.
export class ReadFailure extends Error {
    result: Failure;
    constructor(result: Failure) {
        super(result.error.message);
        this.result = result;
    }
}

export function operationFailure(cause: unknown, message: string, detailLookup = false): Failure {
    if (cause instanceof ReadFailure) return cause.result;
    const { httpStatus, businessCode, kind, uncertain } = (cause ?? {}) as Record<string, unknown>;
    const error: ErrorDetail = { message };
    if (typeof httpStatus === 'number') error.httpStatus = httpStatus;
    if (typeof businessCode === 'number' || typeof businessCode === 'string') error.businessCode = businessCode;
    let status = 'UNAVAILABLE';
    if (uncertain) status = 'UNCERTAIN';
    else if (httpStatus === 401) status = 'UNAUTHENTICATED';
    else if (httpStatus === 403) status = 'FORBIDDEN';
    else if (httpStatus === 429) status = 'RATE_LIMITED';
    else if (httpStatus === 404 || (detailLookup && String(businessCode) === '40085')) status = 'NOT_FOUND';
    else if (kind === 'response') status = 'INVALID_RESPONSE';
    else if (kind === 'business' || (kind === 'http' && typeof httpStatus === 'number' && httpStatus < 500)) status = 'CLOUD_ERROR';
    return { ok: false, status, data: null, error };
}
