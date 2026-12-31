export const maxBodyBytes = 10 * 1024 * 1024;
export class PayloadTooLarge extends Error {
    readonly code = 'PAYLOAD_TOO_LARGE';
    constructor(source = 'Local request body') { super(source + ' exceeds ' + maxBodyBytes / 1024 ** 2 + ' MiB'); }
}
