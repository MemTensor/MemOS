import { resourceRoot } from '../runtime/paths.ts';
import { dirname } from 'node:path';
import { captureTransfers, CaptureTransferError } from './capture-transfer.ts';
import { restoreCapture } from '../adapters/_shared/capture-transport.ts';
import { mcpToolContext } from '../mcp/identity.ts';
import { executeMcpTool } from '../mcp/service.ts';
import { createServer, type ServerResponse } from 'node:http';
import { InvalidViewerAsset, loadViewerAssets, viewerAssets, viewerUnavailable } from '../runtime/viewer-assets.ts';
import { runtimeInstanceId } from '../runtime/service-state.ts';
import type { PluginService } from './service.ts';
import { isSqliteBusy } from '../storage/store.ts';
import { CaptureCapacityError } from '../storage/capture-capacity.ts';
import type { AgentEvent } from '../adapters/types.ts';
import { LOCAL_API_VERSION, SUPPORTED_API_VERSIONS, currentRuntimeRevision } from '../runtime/revision.ts';
import { maxBodyBytes, PayloadTooLarge } from '../adapters/_shared/client.ts';
import { personalMemory, adminCommand } from './personal.ts';
import { memoryFilters, memorySpaces, memoryPage, scopedTopics, topicScope } from './memory-browser.ts';
import { SearchIdentity } from './search-identity.ts';
import type { RequestBudget } from '../adapters/_shared/deadline.ts';
import { FileBusy } from './file-io.ts';
import { contextWorkMs, throwIfExpired, withDeadline } from '../adapters/_shared/deadline.ts';
import { unifiedUrl } from '../config/config.ts';

const maxCaptureTransfers = 16;
const hookPosts = new Set(['/api/events', '/api/create-context', '/api/context-delivery']);
const identityPosts = new Set(['/api/bind-context', '/api/search', '/api/mcp-bind-context', '/api/mcp-context', '/api/mcp']);

export function createLocalServer(service: PluginService, lifecycle: () => string = () => 'ready', root = resourceRoot) {
    const runtimeRevision = currentRuntimeRevision();
    let viewer = 'starting';
    const pending = new Set<Promise<unknown>>();
    let retryAt: number;
    const preload = () => {
        retryAt = Infinity;
        return loadViewerAssets(root, pending).then(files => {
            viewer = 'ok';
            return files;
        }, error => {
            // Retry I/O on demand, never poll or reload a known-invalid release.
            if (!(error instanceof InvalidViewerAsset || error instanceof SyntaxError) &&
                error.code !== 'ENOENT' && error.code !== 'ENOTDIR')
                retryAt = viewer === 'starting' ? 0 : Date.now() + 1000;
            viewer = 'unavailable';
            return undefined;
        });
    };
    let assets = preload();
    const viewerFiles = async (res: ServerResponse) => {
        if (!pending.size && Date.now() >= retryAt) assets = preload();
        const files = await assets;
        // Only transient failures have a finite reload time. Round up to HTTP seconds.
        const wait = retryAt - Date.now();
        if (!files && !res.destroyed && Number.isFinite(wait) && wait > 0) res.setHeader('Retry-After', Math.ceil(wait / 1000));
        return files;
    };
    const transfers = captureTransfers(dirname(service.config.path), maxCaptureTransfers, () => service.store.requireCaptureSpace());
    const server = createServer(async (req, res) => {
        const json = (value: unknown, status = 200) => { res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' }); res.end(JSON.stringify(value)); };
        const host = req.headers.host ?? '';
        if (!/^127\.0\.0\.1(?::\d+)?$/.test(host) && !/^localhost(?::\d+)?$/.test(host))
            return json({ error: 'Local access only' }, 403);
        if (req.headers.origin && req.headers.origin !== `http://${host}`)
            return json({ error: 'Cross-origin access denied' }, 403);
        const url = new URL(req.url ?? '/', `http://${host}`), path = url.pathname;
        if (req.method === 'GET' && path === '/api/runtime/diagnostics') return json(service.runtimeDiagnostics());
        const business = !(req.method === 'GET' && (path === '/api/health' || !path.startsWith('/api/')));
        if (path === '/api/health') return json({ ok: true, service: 'memos-project-memory-plugin', apiVersion: LOCAL_API_VERSION,
            spaceAccessRevision: service.spaceAccess.revision, spaceAccessCheckedAt: service.spaceAccess.checkedAt,
            projectNamesRevision: service.projectNames.revision, instanceId: runtimeInstanceId,
            traceExpiryRevision: service.store.traceExpiryRevision,
            capabilities: { ...service.runtimeHealth(), viewer },
            supportedApiVersions: SUPPORTED_API_VERSIONS, runtimeRevision, pid: process.pid, state: lifecycle() });
        const transfer = path === '/api/events' && req.method === 'POST' && req.headers['content-type'] === 'application/octet-stream'
            && !!req.headers['x-memos-transfer'];
        const state = lifecycle();
        if (business && state !== 'ready' && !(state === 'draining' && transfer && transfers.continues(req.headers))) {
            req.resume(); res.setHeader('Retry-After', '1'); return json({ error: 'Local service is upgrading; retry shortly' }, 503);
        }
        const protocol = req.headers['x-memos-api-version'];
        if (business && protocol !== undefined && !SUPPORTED_API_VERSIONS.includes(Number(protocol))) {
            req.resume(); return json({ error: 'Local service protocol is incompatible; reload the Agent plugin' }, 426);
        }
        try {
            if (req.method === 'GET' && !path.startsWith('/api/'))
                return await serveAsset(path, res, json, viewerFiles, runtimeRevision);
            const match = req.headers['if-match'];
            if (req.method === 'GET' && path === '/api/memories/topic-scope') {
                const scope = await topicScope(service, url.searchParams);
                if (match !== undefined && scope?.etag !== match) return json({ error: 'Space access changed; refresh the memory list' }, 412);
                if (!scope) return json({ error: 'Refresh the account Space list to verify access' }, 409);
                res.setHeader('ETag', scope.etag);
                return match === undefined ? json({ spaces: scope.spaces }) : json(undefined, 204);
            }
            if (req.method === 'GET' && path === '/api/memories/topics') {
                const controller = new AbortController();
                const cancel = () => controller.abort();
                res.once('close', cancel);
                try {
                    // A Viewer tab opened before a same-port upgrade still needs exact page totals.
                    const result = match === undefined
                        ? await memoryPage(service, url.searchParams, 'topics', controller.signal)
                        : await scopedTopics(service, url.searchParams, match, controller.signal);
                    if (!res.destroyed) json(result ?? { error: 'Space access changed; refresh the memory list' }, result ? 200 : 412);
                } finally {
                    res.off('close', cancel);
                }
                return;
            }
            let body: Record<string, any> = {};
            if (req.method !== 'GET') {
                if (!transfer && !req.headers['content-type']?.startsWith('application/json'))
                    return json({ error: 'JSON required' }, 415);
                if (Number(req.headers['content-length']) > maxBodyBytes) throw new PayloadTooLarge();
                const text = await transfers.read(req, res, transfer);
                if (typeof text === 'number') return json({ offset: text }, 202);
                try { body = JSON.parse(text || '{}'); }
                catch { throw new Error('Invalid JSON request body'); }
                if (path === '/api/events') restoreCapture(body as AgentEvent);
            }
            const rawDeadline = req.headers['x-memos-deadline-at'];
            const shell = path === '/api/codex-shell-call' || path === '/api/codex-shell-context';
            const deadlineAt = typeof rawDeadline === 'string' && (hookPosts.has(path) || shell || identityPosts.has(path))
                ? Number(rawDeadline) : undefined;
            if (deadlineAt !== undefined) {
                if (!Number.isFinite(deadlineAt)) return json({ error: 'Invalid context preparation deadline' }, 400);
                if (hookPosts.has(path)) {
                    body.deadlineAt = Math.min(deadlineAt, Date.now() + contextWorkMs);
                    throwIfExpired(body.deadlineAt);
                }
            }
            // Keep search deadlines outside the strict host identity and MCP payloads.
            const controller = shell || (deadlineAt !== undefined && identityPosts.has(path)) ? new AbortController() : undefined;
            const cancel = () => controller?.abort();
            if (controller) res.once('close', cancel);
            try {
                await dispatchApi(service, req.method, url, body, json, req.headers['x-memos-context'],
                    { deadlineAt, signal: controller?.signal });
            } finally {
                if (controller) res.off('close', cancel);
            }
        } catch (error) {
            if (res.destroyed) return;
            if (!req.complete) req.resume();
            if (error instanceof PayloadTooLarge) return json({ code: error.code, error: error.message }, 413);
            if (error instanceof CaptureTransferError) {
                if (error.status === 503) res.setHeader('Retry-After', '1');
                return json({ error: error.message, code: error.status === 413 ? 'CAPTURE_TOO_LARGE' : undefined }, error.status);
            }
            if (error instanceof FileBusy) {
                res.setHeader('Retry-After', '2');
                return json({ code: error.code, error: error.message, retryable: true }, 503);
            }
            if (path === '/api/events' && isSqliteBusy(error)) {
                res.setHeader('Retry-After', '1');
                return json({ code: 'SQLITE_BUSY', error: 'Local capture database is busy', retryable: true }, 503);
            }
            if (error instanceof CaptureCapacityError) return json({ error: error.message }, 507);
            json(requestError(service, error), 400);
        } finally {
            transfers.finish(req);
        }
    });
    server.once('close', transfers.close);
    return Object.assign(server, { waitForTransfers: transfers.waitForTransfers });
}

type JsonResponse = (value: unknown, status?: number) => void;

async function serveAsset(path: string, res: ServerResponse, json: JsonResponse,
    assets: (res: ServerResponse) => Promise<ReadonlyMap<string, Buffer> | undefined>, revision: string) {
    const name = path === '/' ? 'index.html' : path.slice(1);
    if (!viewerAssets.some(asset => asset === name)) return json({ error: 'Not found' }, 404);
    const content = (await assets(res))?.get(name);
    if (res.destroyed) return;
    const type = !content || name === 'index.html' ? 'text/html; charset=utf-8'
        : name.endsWith('.css') ? 'text/css' : 'text/javascript';
    const body = content ?? viewerUnavailable;
    res.writeHead(content ? 200 : 503, { 'Content-Type': type, 'Content-Length': body.length,
        'Content-Security-Policy': "default-src 'self'; img-src 'self' data:; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'",
        'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'no-store', 'X-MemOS-Runtime-Revision': revision });
    res.end(body);
}

function requestError(service: PluginService, error: unknown, spaceId?: string) {
    const message = service.error(error);
    service.store.diagnostic(message);
    return { error: message, ...(spaceId ? { spaceId } : {}) };
}

function pagination(params: URLSearchParams) {
    return {
        page: Math.max(1, Number(params.get('page')) || 1),
        size: Math.min(200, Math.max(1, Number(params.get('size')) || 50)),
    };
}

async function dispatchApi(service: PluginService, method: string | undefined, url: URL, body: Record<string, any>, json: JsonResponse,
    hostContext?: unknown, budget: RequestBudget = {}) {
    const path = url.pathname;
    const verification = () => budget.deadlineAt === undefined ? undefined : new SearchIdentity(budget);
    if (method === 'GET' && path === '/api/memories/access') {
        const id = url.searchParams.get('space_id'), since = Number(url.searchParams.get('since'));
        return json({ current: !!id && url.searchParams.has('since') && Number.isSafeInteger(since)
            && !service.spaceAccess.invalidated(since, [id]) });
    }
    if (method === 'GET' && path === '/api/memories/filters')
        return json(memoryFilters(service));
    if (method === 'GET' && path === '/api/memories/spaces')
        return json(await memorySpaces(service, url.searchParams.get('cached') === '1'));
    if (method === 'GET' && path === '/api/memories/entries')
        return json(await memoryPage(service, url.searchParams, 'entries'));
    if (path === '/api/upload-reviews' && method === 'GET')
        return json(service.deliveries.reviews(Number(url.searchParams.get('page') ?? 1)));
    if (path === '/api/upload-reviews' && method === 'POST')
        return json(service.deliveries.resolveReview(body));
    if (path === '/api/diagnostics' && method === 'GET')
        return json(service.store.cloudDiagnostics.list({ endpoint: url.searchParams.get('endpoint') ?? '', page: Number(url.searchParams.get('page') ?? 1), size: Number(url.searchParams.get('size') ?? 50) }));
    if (path === '/api/diagnostics/export' && method === 'GET')
        return json(service.store.cloudDiagnostics.export());
    const diagnostic = path.match(/^\/api\/diagnostics\/([^/]+)$/);
    if (diagnostic && method === 'GET') {
        const record = service.store.cloudDiagnostics.detail(decodeURIComponent(diagnostic[1]!));
        return record ? json(record) : json({ error: 'Diagnostic record not found' }, 404);
    }
    if (path === '/api/create-context' && method === 'POST')
        return json(await service.createContext(body as import('../storage/create-contexts.ts').CreationIdentity));
    if (path === '/api/create' && method === 'POST')
        return json(await service.create(body));
    if (path === '/api/bind-project' && method === 'POST')
        return json(await service.bindDialog(body));
    if (path === '/api/unbind-project' && method === 'POST')
        return json(await service.unbindDialog(body));
    if (path === '/api/spaces/list' && method === 'POST')
        return json(await service.listSpaces(body, hostContext));
    if (path === '/api/project-spaces' && method === 'POST')
        return json(await service.projectSpacesDialog(body));
    if ((path === '/api/codex-shell-call'||path==='/api/shell-call') && method === 'POST')
        return json(await service.shellCalls.register(body, budget));
    if ((path === '/api/codex-shell-context'||path==='/api/shell-context') && method === 'POST')
        return json(await service.shellCalls.redeem(body, budget));
    if ((path === '/api/codex-shell-call/end'||path==='/api/shell-call/end') && method === 'POST')
        return json(service.shellCalls.end(body));
    if (method === 'POST' && (body?.agentType === 'cursor-cli' || body?.agentType === 'qwenwork-cn')) {
        const prefix = body.agentType === 'cursor-cli' ? '/api/cursor-mcp/' : '/api/qwenwork-mcp/';
        if (path === prefix + 'register') return json(await service.keyedMcpCalls.register(body));
        if (path === prefix + 'redeem') return json(await service.keyedMcpCalls.redeemKey(body.agentType, body.key, body.args));
        if (path === prefix + 'end') return json(service.keyedMcpCalls.end(body));
    }
    if (method === 'POST' && body?.agentType === 'grok-build') {
        if (path === '/api/grok-mcp/register') return json(await service.grokMcpCalls.register(body));
        if (path === '/api/grok-mcp/redeem') return json(await service.grokMcpCalls.redeem(body));
        if (path === '/api/grok-mcp/end') return json(service.grokMcpCalls.end(body));
    }
    if (method === 'POST' && path.startsWith('/api/kimi-call/')) {
        if (path === '/api/kimi-call/register') return json(await service.kimiCalls.register(body));
        if (path === '/api/kimi-call/redeem') return json(await service.kimiCalls.redeem(body));
        if (path === '/api/kimi-call/end') return json(service.kimiCalls.end(body));
    }
    if (path === '/api/mcp-bind-context' && method === 'POST') {
        const result = await service.bindMcpContext(body, verification());
        if (result.code) return json({code:result.code,error:'Invalid MCP host context'}, 401);
        return json(result);
    }
    if (path === '/api/bind-context' && method === 'POST')
        return json(await service.bindContext(body, verification()));
    if (path === '/api/config' && method === 'GET')
        return json(service.config.public());
    if (path === '/api/config/reveal-key' && method === 'POST') {
        if (!body || typeof body !== 'object' || Array.isArray(body) || Object.keys(body).length)
            return json({ error: 'This operation does not accept arguments' }, 400);
        return json({ apiKey: service.config.value.apiKey });
    }
    if (path === '/api/mcp-context' && method === 'POST')
        return json(await mcpToolContext(service, body, verification()));
    if (path === '/api/mcp' && method === 'POST')
        return json(await executeMcpTool(service, body, body?.name === 'search_project_memory' ? verification() : undefined));
    if (path === '/api/personal-memory' && method === 'POST')
        return json(await personalMemory(service, body));
    if (path === '/api/admin' && method === 'POST')
        return json(await adminCommand(service, body, hostContext));
    if (path === '/api/activation' && method === 'GET')
        return json({ active: await service.activation({ agentType: url.searchParams.get('agentType') ?? '', cwd: url.searchParams.get('cwd') ?? '',
            nativeSessionId: url.searchParams.get('nativeSessionId') ?? undefined, parentNativeSessionId: url.searchParams.get('parentNativeSessionId') ?? undefined }) });
    if (path === '/api/config' && method === 'PUT') {
        if (typeof body.baseUrl === 'string' && body.baseUrl.trim() && !new URL(body.baseUrl).pathname.replace(/\/+$/, ''))
            body.baseUrl = unifiedUrl(body.baseUrl, '/api/openmem/v1');
        return json(service.configure(body));
    }
    if (path === '/api/connection-test' && method === 'POST') {
        if (body.spaceId !== undefined && typeof body.spaceId !== 'string')
            return json({ error: 'Space ID must be a string' }, 400);
        return json(await service.cloud.probe(body.spaceId));
    }
    if (path === '/api/projects' && method === 'GET')
        return json(url.searchParams.has('agentType') ? await withDeadline(Date.now() + 3000,
            () => service.projects(url.searchParams.get('agentType')!, url.searchParams.get('refresh') === '1'))
            .catch(error => { throw error?.name === 'TimeoutError' ? new FileBusy(service.io.paused) : error; }) : service.store.state().projects);
    if (path === '/api/projects' && method === 'POST') {
        try {
            return json(Object.hasOwn(body, 'spaceId') || Object.hasOwn(body, 'spaceName') ? await service.bindProject(body) : service.store.createProject(String(body.name ?? ''), String(body.root ?? '')));
        } catch (error) {
            const spaceId = error instanceof Error && 'spaceId' in error && typeof error.spaceId === 'string' ? error.spaceId : undefined;
            return json(requestError(service, error, spaceId), 400);
        }
    }
    const projectSpaces = path.match(/^\/api\/projects\/([^/]+)\/spaces$/);
    if (projectSpaces && method === 'GET')
        return json(await service.projectSpaces(decodeURIComponent(projectSpaces[1]!)));
    if (path === '/api/bind' && method === 'POST')
        return json(await service.bind(String(body.objectId ?? ''), String(body.spaceId ?? '')));
    if (path === '/api/bind' && method === 'GET') {
        // The first reader can use a fast rename. Slow discovery stays shared in the background.
        const refreshed = service.projectNames.refreshIfDue();
        if (refreshed) await withDeadline(Date.now() + 80, () => refreshed).catch(() => {});
        return json(service.bindingState());
    }
    if (path === '/api/bind' && method === 'DELETE')
        return json(service.unbind(String(body.objectId ?? ''), String(body.spaceId ?? '')));
    if ((path === '/api/session-index' || path === '/api/overview') && method === 'GET') {
        return json(await (path === '/api/overview' ? service.viewerOverview() : service.sessionIndex()));
    }
    if (path === '/api/state' && method === 'GET') {
        return json(service.state());
    }
    if (path === '/api/sessions' && method === 'GET') {
        const projectId = url.searchParams.get('projectId');
        if (Boolean(projectId) === (url.searchParams.get('scope') === 'unassigned'))
            return json({ error: 'Select a project or the unassigned scope' }, 400);
        const { page, size } = pagination(url.searchParams);
        const result = await service.sessionPage(projectId, page, size);
        return result ? json(result) : json({ error: 'Project not found' }, 404);
    }
    if (path.startsWith('/api/sessions/') && method === 'GET') {
        const id = decodeURIComponent(path.slice('/api/sessions/'.length));
        if (!service.visibleSession(id)) return json({ error: 'Session not found' }, 404);
        const { page, size } = pagination(url.searchParams);
        const byTurn = url.searchParams.get('unit') === 'turn';
        if (byTurn && url.searchParams.get('view') === 'compact')
            return json(service.store.viewerSessionDetail(id, page, size));
        return json(service.store.sessionDetail(id, page, size, byTurn ? 'turn' : 'trace'));
    }
    if (path === '/api/events' && method === 'POST')
        return json(await service.event(body as AgentEvent));
    if (path === '/api/context-delivery' && method === 'POST') {
        service.markContextDelivered(body);
        return json({ ok: true });
    }
    if (path === '/api/add' && method === 'POST')
        return json(await service.add(body));
    if (path === '/api/search' && method === 'POST') {
        if (typeof body.context !== 'string' || !body.context.trim() || 'sessionId' in body || 'conversationId' in body)
            return json({ ok: false, status: 'CONTEXT_MISSING', data: null, error: { message: 'Retrieval requires valid context supplied by the current tool execution' } });
        return json(await service.search(body, verification()));
    }
    if (path.startsWith('/api/adapters')) {
        if (path === '/api/adapters/codex-cli/authorization' && method === 'GET')
            return json(await service.codexAuthorization());
        if (path === '/api/adapters/installed' && method === 'GET')
            return json(await service.installedAdapters());
        const installer = await import('../adapters/installer.ts');
        if (path === '/api/adapters' && method === 'GET')
            return json(await installer.listAgents({ defaultsOnly: url.searchParams.get('defaultsOnly') === '1' }));
        const match = path.match(/^\/api\/adapters\/([^/]+)\/(install|repair|uninstall)$/);
        if (match && method === 'POST')
            return json(await service.changeAdapter(decodeURIComponent(match[1]!), match[2] === 'uninstall', body.skillDirectory));
    }
    return json({ error: 'Not found' }, 404);
}
