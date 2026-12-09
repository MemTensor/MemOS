import { createHmac, randomUUID } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, writeFileSync, renameSync, rmSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { booleanValue, cloudCliConfiguration, personalDefaults } from './cloud-cli.ts';
type HistoryLookback = { count: number; unit: 'days' | 'months' };
export interface Config {
    userId: string;
    installationId: string;
    baseUrl: string;
    personalBaseUrl: string;
    personalDefaults?: Record<string, unknown>;
    apiKey: string;
    apiMode: 'algorithm' | 'engineering';
    authMode: 'none' | 'token' | 'bearer';
    cloudProjectId: string;
    paused: boolean;
    uploadMaxBytes: number;
    historyUploadConfirmCount: number;
    historyLookback: HistoryLookback;
    historyTurnLimit: number;
}
const defaultBaseUrls = {
    algorithm: 'https://legacy-project.example.invalid/product',
    engineering: 'https://legacy-personal.example.invalid/api/openmem/v1',
};
// "algorithm" is the legacy protocol selector, not a classification of its deployment URL.
const defaultAlgorithmProjectId = 'test1';
export const defaultUploadMaxBytes = 39000;
export const defaultHistoryUploadConfirmCount = 100;
// Up to 92 days can fit into three calendar months. Binding time determines the exact cap.
const historyLimits = { days: 92, months: 3, turns: 50_000 } as const;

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
export function connectionIdentity(config: Pick<Config, 'apiMode' | 'baseUrl' | 'cloudProjectId' | 'authMode' | 'apiKey' | 'userId' | 'installationId'>): string {
    const credentials = createHmac('sha256', config.installationId)
        .update(JSON.stringify([config.authMode, config.authMode === 'none' ? '' : config.apiKey, config.userId])).digest('hex');
    return JSON.stringify([config.apiMode, config.baseUrl.replace(/\/+$/, ''), config.apiMode === 'algorithm' ? config.cloudProjectId : '', credentials]);
}
export function connectionError(config: Config): string | undefined {
    if (!config.baseUrl) return '请配置 MemOS API 基址';
    if (config.apiMode === 'algorithm' && !config.cloudProjectId.trim()) return '请配置项目接口的云服务项目 ID';
    if (config.authMode !== 'none' && !config.apiKey.trim()) return '未配置 API Key，请先完成云连接配置';
    return undefined;
}
type SavedConfig = Config & { uploadPauses?: { start: number; end?: number }[]; identityMigration?: { previous: string; next: string } };
function serviceUrl(input: string): string {
    if (typeof input !== 'string') throw new Error('服务地址无效');
    const url = new URL(input);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash)
        throw new Error('服务地址必须为HTTP或HTTPS且不能内嵌凭据、查询或片段');
    return url.href.replace(/\/+$/, '');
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
        this.value = existsSync(this.path) ? JSON.parse(readFileSync(this.path, 'utf8')) : { userId: 'memos-cli', installationId: randomUUID(), baseUrl: defaultBaseUrls.engineering, apiKey: '', paused: false };
        // Import once. A later explicit key clear must not silently restore an old credential.
        const migrateCloudCli = this.value.personalBaseUrl === undefined;
        const legacy = migrateCloudCli && (options.home !== undefined || directory === defaultDataDir()) ? cloudCliConfiguration(options.home ?? homedir()) : { defaults: {} };
        this.value.installationId ||= randomUUID();
        this.value.apiMode ??= 'engineering';
        this.value.authMode ??= 'token';
        this.value.apiKey ??= '';
        if (migrateCloudCli && !this.value.apiKey) this.value.apiKey = legacy.apiKey ?? '';
        this.value.personalBaseUrl ??= legacy.baseUrl ?? defaultBaseUrls.engineering;
        this.value.personalDefaults = { ...legacy.defaults, ...this.value.personalDefaults };
        if (!this.value.cloudProjectId) this.value.cloudProjectId = defaultAlgorithmProjectId;
        this.value.uploadMaxBytes ??= defaultUploadMaxBytes;
        this.value.historyUploadConfirmCount ??= defaultHistoryUploadConfirmCount;
        if (!validLookback(this.value.historyLookback)) this.value.historyLookback = { count: 7, unit: 'days' };
        if (!validTurnLimit(this.value.historyTurnLimit)) this.value.historyTurnLimit = 1_000;
        // Older installations stored only the switch. The start of an existing pause is unknown.
        this.value.uploadPauses ??= this.value.paused ? [{ start: 0 }] : [];
        if (this.value.userId && this.value.userId !== 'memos-cli' && !this.value.identityMigration) {
            this.value.identityMigration = { previous: connectionIdentity(this.value), next: connectionIdentity({ ...this.value, userId: 'memos-cli' }) };
        }
        this.value.userId = 'memos-cli';
        this.previousConnectionIdentity = this.value.identityMigration?.previous;
        this.migratedConnectionIdentity = this.value.identityMigration?.next;
        this.persisted = structuredClone(this.value);
        this.value = this.effective(this.persisted);
        this.save(this.persisted);
    }
    private effective(value: SavedConfig): SavedConfig {
        const result = structuredClone(value), env = this.env;
        result.userId = 'memos-cli';
        result.baseUrl = serviceUrl(env.MEMOS_PROJECT_BASE_URL || result.baseUrl);
        result.personalBaseUrl = serviceUrl(env.MEMOS_PERSONAL_BASE_URL || env.MEMOS_BASE_URL || result.personalBaseUrl);
        if (env.MEMOS_API_KEY) {
            if (/[\r\n]/.test(env.MEMOS_API_KEY)) throw new Error('API Key 无效');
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
        personalBaseUrl?: string;
        personalDefaults?: Record<string, unknown>;
        apiKey?: string;
        apiMode?: Config['apiMode'];
        authMode?: Config['authMode'];
        cloudProjectId?: string;
        paused?: boolean;
        uploadMaxBytes?: number;
        historyUploadConfirmCount?: number;
        historyLookback?: HistoryLookback;
        historyTurnLimit?: number;
    }) {
        if (input.historyUploadConfirmCount !== undefined && (!Number.isSafeInteger(input.historyUploadConfirmCount) || input.historyUploadConfirmCount <= 0))
            throw new Error('历史上传确认条数须为正整数');
        if (input.uploadMaxBytes !== undefined && (!Number.isSafeInteger(input.uploadMaxBytes) || input.uploadMaxBytes <= 0))
            throw new Error('上传字节上限须为正整数');
        if (input.historyLookback !== undefined && !validLookback(input.historyLookback))
            throw new Error('历史时间范围超出允许范围');
        if (input.historyTurnLimit !== undefined && !validTurnLimit(input.historyTurnLimit))
            throw new Error('历史轮数超出允许范围');
        const next = structuredClone(this.persisted);
        if (input.apiMode !== undefined) {
            if (!['algorithm', 'engineering'].includes(input.apiMode)) throw new Error('未知接口类型');
            if (input.baseUrl === undefined && next.baseUrl?.replace(/\/+$/, '') === defaultBaseUrls[next.apiMode])
                next.baseUrl = defaultBaseUrls[input.apiMode];
            next.authMode = input.authMode ?? 'token';
            next.apiMode = input.apiMode;
            if (input.apiMode === 'algorithm' && input.cloudProjectId === undefined && !next.cloudProjectId)
                next.cloudProjectId = defaultAlgorithmProjectId;
        }
        if (input.authMode !== undefined) {
            if (!['none', 'token', 'bearer'].includes(input.authMode)) throw new Error('未知鉴权方式');
            next.authMode = input.authMode;
        }
        if (input.cloudProjectId !== undefined) {
            if (typeof input.cloudProjectId !== 'string') throw new Error('云服务项目 ID 须为字符串');
            next.cloudProjectId = input.cloudProjectId.trim();
        }
        if (input.baseUrl !== undefined) {
            next.baseUrl = serviceUrl(input.baseUrl);
        }
        if (input.personalBaseUrl !== undefined) next.personalBaseUrl = serviceUrl(input.personalBaseUrl);
        if (input.personalDefaults !== undefined) next.personalDefaults = { ...next.personalDefaults, ...personalDefaults(input.personalDefaults) };
        if (input.apiKey !== undefined) {
            if (typeof input.apiKey !== 'string' || /[\r\n]/.test(input.apiKey)) throw new Error('API Key 无效');
            next.apiKey = input.apiKey;
        }
        if (input.paused !== undefined && !!input.paused !== next.paused) {
            next.paused = !!input.paused;
            const time = Date.now();
            const pauses = next.uploadPauses ?? [];
            if (next.paused) next.uploadPauses = [...pauses, { start: time }];
            else next.uploadPauses = [...pauses.slice(0, -1), { start: pauses.at(-1)?.start ?? 0, end: time }];
        }
        if (input.uploadMaxBytes !== undefined) next.uploadMaxBytes = input.uploadMaxBytes;
        if (input.historyUploadConfirmCount !== undefined) next.historyUploadConfirmCount = input.historyUploadConfirmCount;
        if (input.historyLookback !== undefined) next.historyLookback = { count: input.historyLookback.count, unit: input.historyLookback.unit };
        if (input.historyTurnLimit !== undefined) next.historyTurnLimit = input.historyTurnLimit;
        const effective = this.effective(next);
        this.save(next);
        this.persisted = next;
        this.value = effective;
        this.revision++;
        return this.public();
    }
    public() { const { apiKey, installationId: _installationId, uploadPauses: _pauses, identityMigration: _migration, ...rest } = this.value; const error = connectionError(this.value); return { ...rest, historyLimits, keyConfigured: !!apiKey, apiKeyLength: Array.from(apiKey).length, connectionConfigured: !error, connectionError: error ?? null }; }
}
