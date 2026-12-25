import { internalId } from '../storage/internal-ids.ts';
import { createHmac, randomUUID } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, writeFileSync, renameSync, rmSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { booleanValue, cloudCliConfiguration, personalDefaults } from './cloud-cli.ts';
type HistoryLookback = { count: number; unit: 'days' | 'months' };
export interface Config {
    userId: string;
    // Project writes only. Changing this label must not change the connection or recall identity.
    uploadUserId: string;
    installationId: string;
    baseUrl: string;
    personalDefaults?: Record<string, unknown>;
    apiKey: string;
    authMode: 'none' | 'token' | 'bearer';
    paused: boolean;
    uploadMaxTokens: number;
    historyLookback: HistoryLookback;
    historyTurnLimit: number;
}
const defaultDomain = 'https://memos.memtensor.cn/api';
const defaultPrefix = '/openmem/v1';
const defaultBaseUrl = defaultDomain + defaultPrefix;
const legacySetupBaseUrl = 'https://memos.example.invalid/api/openmem/v1';
export const defaultUploadMaxTokens = 17500;
// Up to 92 days can fit into three calendar months. Binding time determines the exact cap.
const historyLimits = { days: 92, months: 3, turns: 50_000 } as const;

function validUploadUserId(value: unknown): value is string {
    return typeof value === 'string' && /^[A-Za-z0-9_-]{1,20}$/.test(value);
}
function validLookback(range: HistoryLookback | null | undefined): boolean {
    return !!range && (range.unit === 'days' || range.unit === 'months')
        && Number.isSafeInteger(range.count) && range.count >= 1 && range.count <= historyLimits[range.unit];
}
function validTurnLimit(limit: number): boolean {
    return Number.isSafeInteger(limit) && limit >= 1 && limit <= historyLimits.turns;
}

export function shiftCalendarMonths(date: Date, months: number): Date {
    const result = new Date(date);
    const month = date.getMonth() + months;
    const lastDay = new Date(date.getFullYear(), month + 1, 0).getDate();
    result.setMonth(month, Math.min(date.getDate(), lastDay));
    return result;
}

export const defaultDataDir = () => process.env.MEMOS_PM_DATA_DIR ?? join(homedir(), '.memos-project-memory');
export function connectionIdentity(config: Pick<Config, 'baseUrl' | 'authMode' | 'apiKey' | 'userId' | 'installationId'>): string {
    const credentials = createHmac('sha256', config.installationId)
        .update(JSON.stringify([config.authMode, config.authMode === 'none' ? '' : config.apiKey, config.userId])).digest('hex');
    // Hash the full legacy namespace so migration retains credential ownership.
    return internalId('connection', JSON.stringify(['engineering', config.baseUrl.replace(/\/+$/, ''), '', credentials]));
}
export function connectionError(config: Config): string | undefined {
    if (!config.baseUrl) return 'Configure the MemOS API base URL';
    if (config.authMode !== 'none' && !config.apiKey.trim()) return 'API key is not configured; configure the cloud connection first';
    return undefined;
}
type SavedConfig = Config & { cloudCliImported?: boolean; uploadPauses?: { start: number; end?: number }[]; identityMigration?: { previous: string; next: string } };
function serviceUrl(input: string): string {
    if (typeof input !== 'string') throw new Error('Invalid service URL');
    const url = new URL(input);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash)
        throw new Error('Service URL must use HTTP or HTTPS without embedded credentials, query, or fragment');
    return url.href.replace(/\/+$/, '');
}
export function unifiedUrl(domain: string, prefix: string): string {
    const base = serviceUrl(domain);
    if (typeof prefix !== 'string' || prefix && (!prefix.startsWith('/') || prefix.startsWith('//') || /[?#\\]/.test(prefix)))
        throw new Error('MEMOS_API_PREFIX must be a path prefix starting with /');
    let decoded: string;
    try { decoded = decodeURIComponent(prefix); } catch { throw new Error('Invalid MEMOS_API_PREFIX encoding'); }
    if (decoded.split('/').some(part => part === '.' || part === '..') || /[?#\\]/.test(decoded))
        throw new Error('MEMOS_API_PREFIX cannot contain path traversal, query, or fragment');
    const path = prefix.replace(/\/+$/, '');
    return path && !base.endsWith(path) ? base + path : base;
}
export class Configuration {
    value: SavedConfig;
    private persisted: SavedConfig;
    private env: NodeJS.ProcessEnv;
    path: string;
    revision = 0;
    previousConnectionIdentity?: string;
    migratedConnectionIdentity?: string;
    constructor(directory: string, options: { env?: NodeJS.ProcessEnv; home?: string } = {}) {
        this.env = options.env ?? process.env;
        mkdirSync(directory, { recursive: true, mode: 0o700 });
        this.path = join(directory, 'config.json');
        const hasSavedConfig = existsSync(this.path);
        const saved: SavedConfig & { personalBaseUrl?: string; apiMode?: unknown; cloudProjectId?: unknown; uploadMaxBytes?: unknown; historyUploadConfirmCount?: unknown } = hasSavedConfig ? JSON.parse(readFileSync(this.path, 'utf8')) : { userId: 'memos-cli', installationId: randomUUID(), baseUrl: defaultBaseUrl, apiKey: '', paused: false };
        const hadSplitAddress = Object.hasOwn(saved, 'personalBaseUrl');
        if (hadSplitAddress) {
            saved.baseUrl = legacySetupBaseUrl;
        }
        delete saved.personalBaseUrl;
        delete saved.apiMode;
        delete saved.cloudProjectId;
        // An old byte limit is not a token budget. Use the current environment's default.
        delete saved.uploadMaxBytes;
        delete saved.historyUploadConfirmCount;
        this.value = saved;
        // Import once. A later explicit key clear must not silently restore an old credential.
        const migrateCloudCli = !this.value.cloudCliImported && !hadSplitAddress;
        const legacy = migrateCloudCli && (options.home !== undefined || directory === defaultDataDir()) ? cloudCliConfiguration(options.home ?? homedir()) : { defaults: {} };
        this.value.installationId ||= randomUUID();
        this.value.authMode ??= 'token';
        this.value.apiKey ??= '';
        if (migrateCloudCli && !this.value.apiKey && legacy.apiKey) {
            this.value.apiKey = legacy.apiKey;
            // Keep the setup address for an imported Key whose cloud endpoint was not verified.
            if (!hasSavedConfig) this.value.baseUrl = legacySetupBaseUrl;
        }
        this.value.cloudCliImported = true;
        this.value.personalDefaults = { ...legacy.defaults, ...this.value.personalDefaults };
        this.value.uploadMaxTokens ??= defaultUploadMaxTokens;
        if (!validLookback(this.value.historyLookback)) this.value.historyLookback = { count: 7, unit: 'days' };
        if (!validTurnLimit(this.value.historyTurnLimit)) this.value.historyTurnLimit = 1_000;
        // Older installations stored only the switch. The start of an existing pause is unknown.
        this.value.uploadPauses ??= this.value.paused ? [{ start: 0 }] : [];
        if (this.value.userId && this.value.userId !== 'memos-cli' && !this.value.identityMigration) {
            this.value.identityMigration = { previous: connectionIdentity(this.value), next: connectionIdentity({ ...this.value, userId: 'memos-cli' }) };
        }
        this.value.userId = 'memos-cli';
        if (!validUploadUserId(this.value.uploadUserId)) this.value.uploadUserId = 'memos-cli';
        this.previousConnectionIdentity = this.value.identityMigration?.previous;
        this.migratedConnectionIdentity = this.value.identityMigration?.next;
        this.persisted = structuredClone(this.value);
        this.value = this.effective(this.persisted);
        this.save(this.persisted);
    }
    private effective(value: SavedConfig): SavedConfig {
        const result = structuredClone(value), env = this.env;
        result.userId = 'memos-cli';
        if (env.MEMOS_BASE_URL !== undefined || env.MEMOS_API_PREFIX !== undefined) {
            result.baseUrl = unifiedUrl(env.MEMOS_BASE_URL ?? defaultDomain, env.MEMOS_API_PREFIX ?? defaultPrefix);
        } else result.baseUrl = serviceUrl(result.baseUrl);
        if (env.MEMOS_API_KEY) {
            if (/[\r\n]/.test(env.MEMOS_API_KEY)) throw new Error('Invalid API key');
            result.apiKey = env.MEMOS_API_KEY;
        }
        const defaults = { ...result.personalDefaults };
        for (const [key, variable] of Object.entries({ conversation_id: 'MEMOS_CONVERSATION_ID', framework: 'MEMOS_FRAMEWORK', agent_id: 'MEMOS_AGENT_ID', app_id: 'MEMOS_APP_ID', run_id: 'MEMOS_RUN_ID' }))
            if (env[variable]) defaults[key] = env[variable];
        if (env.MEMOS_MULTI_VIEW_ENABLED) defaults.multi_view_enabled = booleanValue(env.MEMOS_MULTI_VIEW_ENABLED);
        result.personalDefaults = defaults;
        return result;
    }
    completeIdentityMigration() {
        if (!this.persisted.identityMigration) return;
        const next = structuredClone(this.persisted);
        delete next.identityMigration;
        this.save(next);
        this.persisted = next;
        this.value = this.effective(next);
        this.previousConnectionIdentity = undefined;
        this.migratedConnectionIdentity = undefined;
    }
    historyWindow(boundAt: string) {
        const end = new Date(boundAt);
        const range = this.value.historyLookback;
        let start: Date;
        if (range.unit === 'months') {
            start = shiftCalendarMonths(end, -range.count);
        } else {
            start = new Date(end);
            start.setDate(start.getDate() - range.count);
            const earliest = shiftCalendarMonths(end, -historyLimits.months);
            if (start < earliest) start = earliest;
        }
        return { from: start.toISOString(), cutoff: end.toISOString(), limit: this.value.historyTurnLimit };
    }
    save(value = this.persisted) {
        const temporary = this.path + '.' + randomUUID() + '.tmp';
        try {
            writeFileSync(temporary, JSON.stringify(value, null, 2) + '\n', { mode: 0o600 });
            renameSync(temporary, this.path);
        } finally { rmSync(temporary, { force: true }); }
    }
    update(input: {
        baseUrl?: string;
        personalDefaults?: Record<string, unknown>;
        apiKey?: string;
        authMode?: Config['authMode'];
        paused?: boolean;
        uploadUserId?: string;
        uploadMaxTokens?: number;
        historyLookback?: HistoryLookback;
        historyTurnLimit?: number;
    }) {
        if (Object.hasOwn(input, 'uploadMaxBytes')) throw new Error('Upload capacity now uses token counts; use uploadMaxTokens');
        if (Object.hasOwn(input, 'apiMode') || Object.hasOwn(input, 'cloudProjectId')) throw new Error('Algorithm protocol and cloud project ID settings are no longer supported; use the engineering API URL');
        if (input.uploadMaxTokens !== undefined && (!Number.isSafeInteger(input.uploadMaxTokens) || input.uploadMaxTokens <= 0))
            throw new Error('The upload token limit must be a positive integer');
        if (input.historyLookback !== undefined && !validLookback(input.historyLookback))
            throw new Error('History time range exceeds the allowed range');
        if (input.historyTurnLimit !== undefined && !validTurnLimit(input.historyTurnLimit))
            throw new Error('History turn count exceeds the allowed range');
        const next = structuredClone(this.persisted);
        if (input.uploadUserId !== undefined) {
            if (!validUploadUserId(input.uploadUserId)) throw new Error('Upload username must contain 1-20 English letters, digits, hyphens or underscores');
            next.uploadUserId = input.uploadUserId;
        }
        if (input.authMode !== undefined) {
            if (!['none', 'token', 'bearer'].includes(input.authMode)) throw new Error('Unknown authentication mode');
            next.authMode = input.authMode;
        }
        if (input.baseUrl !== undefined) {
            next.baseUrl = serviceUrl(input.baseUrl);
        }
        if (input.personalDefaults !== undefined) next.personalDefaults = { ...next.personalDefaults, ...personalDefaults(input.personalDefaults) };
        if (input.apiKey !== undefined) {
            if (typeof input.apiKey !== 'string' || /[\r\n]/.test(input.apiKey)) throw new Error('Invalid API key');
            next.apiKey = input.apiKey;
        }
        if (input.paused !== undefined && !!input.paused !== next.paused) {
            next.paused = !!input.paused;
            const time = Date.now();
            const pauses = next.uploadPauses ?? [];
            if (next.paused) next.uploadPauses = [...pauses, { start: time }];
            else next.uploadPauses = [...pauses.slice(0, -1), { start: pauses.at(-1)?.start ?? 0, end: time }];
        }
        if (input.uploadMaxTokens !== undefined) next.uploadMaxTokens = input.uploadMaxTokens;
        if (input.historyLookback !== undefined) next.historyLookback = { count: input.historyLookback.count, unit: input.historyLookback.unit };
        if (input.historyTurnLimit !== undefined) next.historyTurnLimit = input.historyTurnLimit;
        const effective = this.effective(next);
        this.save(next);
        this.persisted = next;
        this.value = effective;
        this.revision++;
        return this.public();
    }
    public() { const { apiKey, installationId: _installationId, uploadPauses: _pauses, identityMigration: _migration, cloudCliImported: _imported, ...rest } = this.value; const error = connectionError(this.value); return { ...rest, historyLimits, keyConfigured: !!apiKey, apiKeyLength: Array.from(apiKey).length, connectionConfigured: !error, connectionError: error ?? null }; }
}
