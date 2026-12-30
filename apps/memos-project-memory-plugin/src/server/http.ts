import { resourceRoot, sourceRuntime } from '../runtime/paths.ts';
import { dirname } from 'node:path';
import { captureTransfers, CaptureTransferError } from './capture-transfer.ts';
import { restoreCapture } from '../adapters/_shared/capture-transport.ts';
import { mcpToolContext } from '../mcp/identity.ts';
import { executeMcpTool } from '../mcp/service.ts';
import { createServer, type ServerResponse } from 'node:http';
import { readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import type { PluginService } from './service.ts';
import { CaptureCapacityError } from '../storage/capture-capacity.ts';
import type { AgentEvent } from '../adapters/types.ts';
import { LOCAL_API_VERSION, SUPPORTED_API_VERSIONS, currentRuntimeRevision } from '../runtime/revision.ts';
import { maxBodyBytes, PayloadTooLarge } from '../adapters/_shared/client.ts';
import { personalMemory, adminCommand } from './personal.ts';
import { memoryFilters, memorySpaces, memoryPage, scopedTopics, showSpace, topicScope } from './memory-browser.ts';
import { contextWorkMs, throwIfExpired } from '../adapters/_shared/deadline.ts';
import { unifiedUrl, UserIdConfirmationRequired } from '../config/config.ts';

const maxCaptureTransfers = 16;
const hookPosts = new Set(['/api/events', '/api/create-context', '/api/context-delivery']);

export function createLocalServer(service: PluginService, lifecycle: () => string = () => 'ready') {
    const runtimeRevision = currentRuntimeRevision();
    const transfers = captureTransfers(dirname(service.config.path), maxCaptureTransfers, () => service.store.requireCaptureSpace());
    const server = createServer(async (req, res) => {
        const json = (value: unknown, status = 200) => { res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' }); res.end(JSON.stringify(value)); };
        const host = req.headers.host ?? '';
        if (!/^127\.0\.0\.1(?::\d+)?$/.test(host) && !/^localhost(?::\d+)?$/.test(host))
            return json({ error: 'Local access only' }, 403);
        if (req.headers.origin && req.headers.origin !== `http://${host}`)
            return json({ error: 'Cross-origin access denied' }, 403);
        const url = new URL(req.url ?? '/', `http://${host}`), path = url.pathname;
        const business = !(req.method === 'GET' && (path === '/api/health' || !path.startsWith('/api/')));
        if (path === '/api/health') return json({ ok: true, service: 'memos-project-memory-plugin', apiVersion: LOCAL_API_VERSION,
            spaceAccessRevision: service.spaceAccess.revision, spaceAccessCheckedAt: service.spaceAccess.checkedAt,
            supportedApiVersions: SUPPORTED_API_VERSIONS, runtimeRevision, pid: process.pid, state: lifecycle() });
        if (business && lifecycle() !== 'ready') { req.resume(); res.setHeader('Retry-After', '1'); return json({ error: 'Local service is upgrading; retry shortly' }, 503); }
        const protocol = req.headers['x-memos-api-version'];
        if (business && protocol !== undefined && !SUPPORTED_API_VERSIONS.includes(Number(protocol))) {
            req.resume(); return json({ error: 'Local service protocol is incompatible; reload the Agent plugin' }, 426);
        }
        try {
            if (req.method === 'GET' && !path.startsWith('/api/'))
                return await serveAsset(path, res, json);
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
                const transfer = path === '/api/events' && req.method === 'POST' && req.headers['content-type'] === 'application/octet-stream'
                    ? req.headers['x-memos-transfer'] : undefined;
                if (!transfer && !req.headers['content-type']?.startsWith('application/json'))
                    return json({ error: 'JSON required' }, 415);
                const tooLarge = () => {
                    // Discard the remaining stream so the sender can read the early response.
                    req.resume();
                    const error = new PayloadTooLarge();
                    json({ code: error.code, error: error.message }, 413);
                };
                if (Number(req.headers['content-length']) > maxBodyBytes) return tooLarge();
                const chunks: Buffer[] = [];
                let bytes = 0;
                for await (const chunk of req.iterator({ destroyOnReturn: false })) {
                    bytes += chunk.length;
                    if (bytes > maxBodyBytes) return tooLarge();
                    chunks.push(chunk);
                }
                const payload = Buffer.concat(chunks, bytes);
                const text = transfer ? await transfers.receive(req.headers, payload) : payload.toString('utf8');
                if (typeof text === 'number') return json({ offset: text }, 202);
                body = JSON.parse(text || '{}');
                if (path === '/api/events') restoreCapture(body as AgentEvent);
            }
            const rawDeadline = req.headers['x-memos-deadline-at'];
            if (hookPosts.has(path) && typeof rawDeadline === 'string') {
                const deadlineAt = Number(rawDeadline);
                if (!Number.isFinite(deadlineAt)) return json({ error: 'Invalid context preparation deadline' }, 400);
                body.deadlineAt = Math.min(deadlineAt, Date.now() + contextWorkMs);
                throwIfExpired(body.deadlineAt);
            }
            await dispatchApi(service, req.method, url, body, json, req.headers['x-memos-context']);
        } catch (error) {
            if (res.destroyed) return;
            if (error instanceof CaptureTransferError) return json({ error: error.message }, error.status);
            if (error instanceof CaptureCapacityError) return json({ error: error.message }, 507);
            if (error instanceof UserIdConfirmationRequired)
                return json({ error: error.message, userIdChange: error.change }, 409);
            json(requestError(service, error), 400);
        }
    });
    server.once('close', transfers.close);
    return server;
}

type JsonResponse = (value: unknown, status?: number) => void;

async function serveAsset(path: string, res: ServerResponse, json: JsonResponse) {
    const name = path === '/' ? 'index.html' : path.slice(1);
    if (!['index.html', 'app.js', 'topic-pager.js', 'view.js', 'i18n.js', 'style.css', 'markdown-it.js'].includes(name))
        return json({ error: 'Not found' }, 404);
    const asset = name === 'markdown-it.js' && sourceRuntime
        ? new URL(import.meta.resolve('markdown-it/browser'))
        : new URL(`viewer/${name}`, resourceRoot);
    const content = await readFile(fileURLToPath(asset));
    res.writeHead(200, { 'Content-Type': name.endsWith('.css') ? 'text/css' : name.endsWith('.js') ? 'text/javascript' : 'text/html; charset=utf-8', 'Content-Security-Policy': "default-src 'self'; img-src 'self' data:; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'", 'Cache-Control': 'no-store' });
    res.end(content);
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

async function dispatchApi(service: PluginService, method: string | undefined, url: URL, body: Record<string, any>, json: JsonResponse, hostContext?: unknown) {
    const path = url.pathname;
    if (method === 'GET' && path === '/api/memories/access') {
        const id = url.searchParams.get('space_id'), since = Number(url.searchParams.get('since'));
        return json({ current: !!id && url.searchParams.has('since') && Number.isSafeInteger(since)
            && !service.spaceAccess.invalidated(since, [id]) });
    }
    if (method === 'GET' && path === '/api/memories/filters')
        return json(memoryFilters(service));
    if (method === 'GET' && path === '/api/memories/spaces')
        return json(await memorySpaces(service));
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
    if (path === '/api/spaces/show' && method === 'POST')
        return json(await showSpace(service, body, hostContext));
    if (path === '/api/spaces/switch' && method === 'POST')
        return json(await service.spaceSwitch.run(body, hostContext));
    if (path === '/api/project-spaces' && method === 'POST')
        return json(await service.projectSpacesDialog(body));
    if ((path === '/api/codex-shell-call'||path==='/api/shell-call') && method === 'POST')
        return json(await service.shellCalls.register(body));
    if ((path === '/api/codex-shell-context'||path==='/api/shell-context') && method === 'POST')
        return json(await service.shellCalls.redeem(body));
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
        const result = await service.bindMcpContext(body);
        if (result.code) return json({code:result.code,error:'Invalid MCP host context'}, 401);
        return json(result);
    }
    if (path === '/api/bind-context' && method === 'POST')
        return json(await service.bindContext(body));
    if (path === '/api/config' && method === 'GET')
        return json(service.config.public());
    if (path === '/api/config/reveal-key' && method === 'POST') {
        if (!body || typeof body !== 'object' || Array.isArray(body) || Object.keys(body).length)
            return json({ error: 'This operation does not accept arguments' }, 400);
        return json({ apiKey: service.config.value.apiKey });
    }
    if (path === '/api/mcp-context' && method === 'POST')
        return json(await mcpToolContext(service, body));
    if (path === '/api/mcp' && method === 'POST')
        return json(await executeMcpTool(service, body));
    if (path === '/api/personal-memory' && method === 'POST')
        return json(await personalMemory(service, body));
    if (path === '/api/admin' && method === 'POST')
        return json(await adminCommand(service, body, hostContext));
    if (path === '/api/activation' && method === 'GET')
        return json({ active: await service.activation({ agentType: url.searchParams.get('agentType') ?? '', cwd: url.searchParams.get('cwd') ?? '',
            nativeSessionId: url.searchParams.get('nativeSessionId') ?? undefined, parentNativeSessionId: url.searchParams.get('parentNativeSessionId') ?? undefined }) });
    if (path === '/api/config' && method === 'PUT') {
        if (typeof body.baseUrl === 'string' && !new URL(body.baseUrl).pathname.replace(/\/+$/, ''))
            body.baseUrl = unifiedUrl(body.baseUrl, '/api/openmem/v1');
        return json(service.configure(body));
    }
    if (path === '/api/connection-test' && method === 'POST') {
        if (body.spaceId !== undefined && typeof body.spaceId !== 'string')
            return json({ error: 'Space ID must be a string' }, 400);
        return json(await service.cloud.probe(body.spaceId));
    }
    if (path === '/api/projects' && method === 'GET')
        return json(url.searchParams.has('agentType') ? await service.projects(url.searchParams.get('agentType')!, url.searchParams.get('refresh') === '1') : service.store.state().projects);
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
    if (path === '/api/bind' && method === 'GET')
        return json(service.bindingState());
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
        return json(await service.search(body));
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
