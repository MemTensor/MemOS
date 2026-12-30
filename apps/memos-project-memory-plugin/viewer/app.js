import MarkdownIt from './markdown-it.js';
import { TopicPager } from './topic-pager.js';
import { el, renderTopicMarkdown, statusLabel, sessionTitle, projectBindingTable, workingDirectoryName, spaceBindingItem, projectSessionGroups, sessionStartedAt, sessionUpdatedAt, traceChatTime, taskTurnInline, traceScopeGroups, traceScopeSessions, t, setText, attr, joinText, dateText, errorText, initTranslations, enhanceSelect, setSelectValue, focusSelect, agentDisplayName } from './view.js';

const $ = (selector) => document.querySelector(selector);
initTranslations();
let state = { bindings: [], projects: [], tasks: [], sessions: [], batches: [], recalls: [] };
let config = {}, adapters = [], selectedSession = null, tracePage = 1;
let reloadRequest = 0;
const memory = { all: false, spaces: null, space: null, topics: null, topic: null, type: 'decision', entries: null, pages: {} };
const memoryTypes = { decision: t("决策"), experience: t("经验"), timeline: t("时间线") };
const memoryFilters = { options: {agents: [], projects: []}, agent: '', project: '', query: '', time: 'all', from: '', to: '' };
const shanghaiDay = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai' });
let topicList, memoryDetailRequest = 0, memoryTrigger;
const memoryTopicPageSize = 12;
let memoryTopicIndex, memoryListRequest = 0;
let projectOptions = [], projectLoad = 0;
let bindingSpaces, bindingSpacesRequest, recoveredSpace;
let bindingSpacesFailed = false;
const projectCache = new Map(), projectSelections = new Map(), projectRequests = new Map();
let projectAgent = '';
let bindingQuery = '';
const bindingPageSize = 10;
let bindingPage = 1;
let projectSpaceMode = 'bind', projectSaving = false, pendingProjectBinding;
let selectedProject, sessionRequest = 0, sessionInfoOpen = true;
const traceProjectMemory = new Map();
let traceTime = 'all', traceDates = { from: '', to: '' };
let serviceError = '';
let reconnectTimer, reconnectAttempt = 0, disconnected = false, connectionCheck;
function queueReconnect() {
  disconnected = true;
  if (reconnectTimer || !globalThis.setTimeout) return;
  const delay = Math.min(1000 * 2 ** Math.min(reconnectAttempt++, 5), 30000);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = undefined;
    if (disconnected) return checkConnection();
  }, delay);
}
function connectionError(error) {
  setText($('#local-status'), serviceError ? t("后台服务需更新") : t("本地服务连接失败"));
  $('#local-status').className = 'warning';
  if (pageName() !== 'overview') notify(errorText(error.message), true);
  if (!serviceError) queueReconnect();
}
let accessRevision, accessPid, accessCheckedAt;
function clearSpaceViews({ keepTopic = false, keepFilters = false } = {}) {
  stopTopics(); projectLoad++;
  memoryListRequest++;
  memoryTopicIndex = undefined;
  clear('#memory-spaces');
  clear('#memory-topics');
  projectCache.clear(); projectRequests.clear(); projectOptions = [];
  bindingSpaces = bindingSpacesRequest = recoveredSpace = undefined;
  bindingSpacesFailed = false;
  state.bindings = [];
  for (const dialog of document.querySelectorAll('.space-detail-dialog[open]')) dialog.close();
  clear('#project-list');
  clear('#binding-pages');
  memory.spaces = null;
  memory.topics = null;
  if (!keepTopic) {
    memory.space = null;
    memoryDetailRequest++;
    if ($('#memory-dialog').open) $('#memory-dialog').close();
    Object.assign(memory, { topic: null, entries: null, pages: {} });
    for (const selector of ['#memory-summary', '#memory-context', '#memory-entry-title', '#memory-topic-id',
        '#memory-entries', '#memory-entry-pages']) clear(selector);
  }
  if (!keepFilters) { memoryFilters.agent = ''; memoryFilters.project = ''; }
  memoryFilters.options = { agents: [], projects: [] };
  renderMemoryFilters();
  renderMemoryBrowser(t("正在读取…"));
}
async function acceptSpaceAccess(health, signal) {
  signal?.throwIfAborted();
  const next = health.spaceAccessRevision, prior = accessRevision, pid = accessPid;
  if (next === undefined || (health.pid === pid && next < prior)) return false;
  const changed = prior !== undefined && (pid !== health.pid || prior !== next);
  let keepTopic = false;
  const topic = memory.topic;
  if (changed && pid === health.pid && topic?.space_id && $('#memory-dialog').open) {
    const query = new URLSearchParams({ space_id: topic.space_id, since: prior });
    const result = await getJson('/api/memories/access?' + query, signal).catch(() => null);
    signal?.throwIfAborted();
    if (prior !== accessRevision || pid !== accessPid) return false;
    keepTopic = result?.current === true && topic === memory.topic;
  }
  accessRevision = next;
  accessPid = health.pid;
  accessCheckedAt = health.spaceAccessCheckedAt;
  if (changed) clearSpaceViews({ keepTopic, keepFilters: pid === health.pid });
  return changed;
}
async function refreshSpaceAccess(signal) {
  const { list } = await getJson('/api/memories/spaces', signal);
  const changed = await acceptSpaceAccess(await getJson('/api/health', signal), signal);
  if (!changed && pageName() === 'projects') {
    bindingSpacesRequest = undefined;
    bindingSpaces = list;
    bindingSpacesFailed = false;
    if (projectSpaceMode === 'bind') renderBindingSpaces();
  }
  return { changed, list };
}
function checkConnection() {
  // The monitor and the reconnect timer may fire together.
  return connectionCheck ??= recoverConnection().finally(() => { connectionCheck = undefined; });
}
async function recoverConnection() {
  let health;
  try {
    health = await api('/api/health');
    if (health.state && health.state !== 'ready') throw new Error('Local service is upgrading');
  } catch (error) { connectionError(error); return; }
  const recovering = disconnected;
  disconnected = false; reconnectAttempt = 0;
  try {
    const changed = await acceptSpaceAccess(health);
    if (!recovering && !changed) return;
    if (recovering && !changed && topicList?.pager && pageName() === 'memories') {
      await showTopicPage(topicList.failed ?? memory.topics?.current ?? 1);
    } else await reload();
    if (changed) notify(t("Space 访问权限或云连接已变更，已更新本地绑定。"));
  } catch (error) { notify(errorText(error.message), true); }
}
async function monitorConnection() {
  await checkConnection();
  setTimeout(monitorConnection, 10000);
}
let settingsTrigger;
let confirmingUserId = false;
const defaultPage = 'projects';
const pageInfo = {
  projects: t("项目与空间"),
  memories: t("记忆列表"),
  sessions: t("会话轨迹"),
  agents: t("Agent 接入"),
  overview: t("运行概览"),
};
let noticeGeneration = 0, noticePage = pageName();
function clearNotices() {
  noticeGeneration++; noticePage = pageName();
  for (const selector of ['#notice', '#agent-notice']) {
    const notice = $(selector); setText(notice, ''); notice.hidden = true;
  }
}
function notifyAgent(message, error = false, notice = $('#agent-notice')) {
  setText(notice, errorText(message)); notice.hidden = false;
  notice.className = error ? 'notice error' : 'notice';
}
function notify(message, error = false) {
  const notice = $('#notice'); setText(notice, errorText(message)); notice.hidden = false; notice.className = error ? 'notice error' : 'notice';
}
function pageNotifier() {
  const generation = noticeGeneration, name = pageName();
  return (message, error = false) => {
    if (generation === noticeGeneration && name === pageName()) notify(message, error);
  };
}
async function request(path, options = {}) {
  const timeout = globalThis.AbortSignal?.timeout(10000);
  const signal = options.signal ? AbortSignal.any([options.signal, timeout]) : timeout;
  let response;
  try {
    response = await fetch(path, { ...options, signal });
  } catch (error) {
    if (path !== '/api/health' && !signal?.aborted && !['AbortError', 'TimeoutError'].includes(error.name))
      void checkConnection();
    throw error;
  }
  if (response.status === 503 && path !== '/api/health') void checkConnection();
  if (!response.ok) {
    const result = await response.json().catch(() => ({}));
    const error = new Error(result.error?.message ?? result.error ?? result.message ?? `请求失败：${response.status}`);
    error.status = response.status;
    if (typeof result.spaceId === 'string') error.spaceId = result.spaceId;
    if (response.status === 409 && result.userIdChange?.confirmationToken) error.userIdChange = result.userIdChange;
    throw error;
  }
  return response;
}
async function getJson(path, signal) {
  const response = await request(path, { signal });
  const data = await response.json();
  signal?.throwIfAborted();
  return data;
}
async function api(path, body, method = 'POST') {
  if (body === undefined) return getJson(path);
  const response = await request(path, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  return response.json();
}
async function action(button, callback) {
  const report = pageNotifier();
  button.disabled = true;
  try { await callback(); } catch (error) { report(errorText(error.message), true); } finally { button.disabled = false; }
}
function clear(selector) { const target = $(selector); setText(target, ''); target.replaceChildren(); return target; }
function empty(target, message) { target.append(el('div', message, 'empty')); }
function badge(status, override) {
  const tone = ['failed', 'blocked', 'processing-failed', 'UNAVAILABLE', 'unavailable'].includes(status) ? ' error' : ['pending', 'deferred', 'expired', 'waiting_space', 'uncertain', 'unverified'].includes(status) ? ' warning' : '';
  return el('span', override ?? statusLabel(status), `badge${tone}`);
}
function button(text, callback, className = 'secondary') {
  const node = el('button', text, className); node.type = 'button'; node.addEventListener('click', () => action(node, callback)); return node;
}
function info(target, rows) {
  const list = el('dl', '', 'metadata');
  for (const [title, value] of rows) list.append(el('dt', title), el('dd', value == null || value === '' ? '—' : value));
  target.append(list);
  return list;
}
function formatDate(value) { return dateText(value); }
function pageName() {
  const name = window.location.hash.slice(1);
  return Object.hasOwn(pageInfo, name) ? name : defaultPage;
}
function showPage(name) {
  if (serviceError) { notify(serviceError, true); return; }
  if (!Object.hasOwn(pageInfo, name)) name = defaultPage;
  if (window.location.hash !== `#${name}`) window.location.hash = `#${name}`;
  else { const report = pageNotifier(); return reload().catch(error => report(errorText(error.message), true)); }
}
function renderPage() {
  if (pageName() === 'overview') return renderOverview();
  if (pageName() === 'projects') return renderProjects();
  if (pageName() === 'sessions') {
    if (selectedSession && $('#session-detail').dataset.loading === 'true') void openSession(selectedSession, tracePage);
    else renderSessions();
  }
  if (pageName() === 'agents') return renderAgents({ backgroundAuthorization: true });
}
async function reload() {
  const name = pageName(), request = ++reloadRequest;
  if (noticePage !== name) clearNotices();
  if (name !== 'sessions') sessionRequest++;
  if (name !== 'memories') {
    memoryListRequest++;
    memoryTopicIndex = undefined;
    if (memory.all) { stopTopics(); renderMemoryTable(); memory.all = false; }
    memoryDetailRequest++;
    if ($('#memory-dialog').open) $('#memory-dialog').close();
  }
  document.querySelectorAll('.page').forEach(node => { node.hidden = node.id !== name; });
  document.querySelectorAll('.nav').forEach(node => { node.classList.toggle('active', node.dataset.page === name); attr(node, 'aria-current', node.dataset.page === name ? 'page' : 'false'); });
  setText($('#page-title'), pageInfo[name]);
  try {
    const health = await api('/api/health');
    if (request !== reloadRequest || name !== pageName()) return;
    if (health.apiVersion !== 19 && !health.supportedApiVersions?.includes(19)) {
      serviceError = '后台服务版本已过期，请重新打开 Viewer 更新服务。';
      throw new Error(serviceError);
    }
    if (health.state && health.state !== 'ready') throw new Error('Local service is upgrading');
    await acceptSpaceAccess(health);
    if (request !== reloadRequest || name !== pageName()) return;
    serviceError = '';
    if (name === 'memories') return memory.all ? startTopics() : loadMemorySpaces();
    const [nextState, nextConfig, nextAdapters] = await Promise.all([
      name === 'projects' ? api('/api/bind').then(bindings => ({ bindings }))
        : name === 'agents' ? null : api(name === 'sessions' ? '/api/session-index' : '/api/overview'),
      api('/api/config'), name === 'agents' ? null : api('/api/adapters/installed'),
    ]);
    if (request !== reloadRequest || name !== pageName()) return;
    if (nextState) state = nextState;
    config = nextConfig;
    if (nextAdapters) adapters = nextAdapters;
    await renderPage();
    if (request === reloadRequest && window.location.hash === '#settings') openSettings();
  } catch (error) {
    if (request === reloadRequest && name === pageName()) throw error;
  }
}
function topicId(topic) { return topic?.id || topic?.topic_id; }
async function memoryPage(kind, params, page, size = 10) {
  const read = number => api('/api/memories/' + kind + '?' + new URLSearchParams({ ...params, page: number, size }));
  const result = await read(page);
  // A refresh can remove the last records from a page.
  return page > 1 && page > result.pages ? read(Math.max(1, result.pages)) : result;
}
function setFilterOptions(select, allLabel, choices, selected) {
  // Keep an active filter visible until the user clears it, even if its binding was removed.
  if (selected && !choices.some(([id]) => id === selected)) {
    const previous = select.selectedOptions?.[0], name = previous?.getAttribute('data-option-name');
    choices.push([selected, name || previous?.textContent || selected, name ? previous.getAttribute('data-option-detail') ?? '' : undefined]);
  }
  select.replaceChildren();
  for (const [id, label, detail] of [['', allLabel], ...choices]) {
    const option = detail === undefined ? el('option', label) : namedOption(id, label, detail, ' · ');
    option.value = id; select.append(option);
  }
  setSelectValue(select, selected);
}
function renderMemoryFilters() {
  const {agents, projects} = memoryFilters.options;
  const available = projects.filter(project => !memoryFilters.agent || project.agent_types.includes(memoryFilters.agent));
  for (const prefix of ['#memory-', '#all-memory-']) {
    setFilterOptions($(prefix + 'agent'), t("全部 Agent"), agents.map(id =>
      [id, memoryAgentName(id)]), memoryFilters.agent);
    setFilterOptions($(prefix + 'project'), t("全部项目"), available.map(project =>
      [project.id, project.name, project.root ?? '']), memoryFilters.project);
  }
}
function memoryAgentName(id) {
  return agentDisplayName(id, memoryFilters.options.agent_names?.[id] ?? agentName(id));
}
function memoryBindingQuery() {
  const { agent, project } = memoryFilters;
  return {
    ...(agent ? { agent } : {}),
    ...(project ? { project } : {}),
  };
}
function spaceBindingsForFilters() {
  const { agent, project, options } = memoryFilters;
  return (options.space_bindings ?? []).filter(binding => (!agent || binding.agent_type === agent)
    && (!project || binding.project_id === project));
}
function visibleMemorySpaces() {
  const spaces = memory.spaces ?? [];
  if (!memoryFilters.agent && !memoryFilters.project) return spaces;
  const ids = new Set(spaceBindingsForFilters().map(binding => binding.space_id));
  return spaces.filter(space => ids.has(space.space_id));
}
async function loadMemorySpaces(spaceList) {
  memoryTopicIndex = undefined;
  const request = ++memoryListRequest;
  const current = () => request === memoryListRequest && pageName() === 'memories';
  clearNotices();
  if (!memory.spaces) renderMemoryBrowser(t("正在读取…"));
  attr($('#memory-spaces'), 'aria-busy', 'true');
  try {
    const list = spaceList ?? (await api('/api/memories/spaces')).list;
    if (!current()) return;
    const options = await api('/api/memories/filters');
    if (!current()) return;
    memory.spaces = [...new Map(list.filter(space => space?.space_id).map(space => [space.space_id, space])).values()];
    memoryFilters.options = options;
    renderMemoryFilters();
    if (memory.space) {
      memory.space = visibleMemorySpaces().find(space => space.space_id === memory.space.space_id) ?? null;
      if (!memory.space) {
        memory.topics = null;
        if ($('#memory-dialog').open) $('#memory-dialog').close();
      }
    }
    renderMemoryBrowser();
  } catch (error) {
    if (current()) {
      if (!memory.spaces) renderMemoryBrowser(t("读取失败，请刷新重试。"));
      notify(errorText(error.message), true);
    }
    return;
  } finally {
    if (current()) attr($('#memory-spaces'), 'aria-busy', 'false');
  }
  if (current() && memory.space) return loadMemoryTopics();
}
function openMemorySpace(space) {
  memory.space = space;
  memory.topics = null;
  memoryFilters.query = '';
  memoryTopicIndex = undefined;
  $('#memory-topic-search').value = '';
  renderMemoryBrowser(t("正在读取…"));
  window.scrollTo?.({ top: 0 });
  $('#memory-space-title').focus();
  return loadMemoryTopics(1);
}
function openAllTopics() {
  memoryListRequest++;
  memoryTopicIndex = undefined;
  memory.all = true;
  memory.space = memory.topics = null;
  renderMemoryBrowser(t("正在读取…"));
  window.scrollTo?.({ top: 0 });
  $('#memory-space-title').focus();
  return startTopics();
}
function backToMemorySpaces() {
  const fromAll = memory.all;
  if (fromAll) {
    stopTopics();
    renderMemoryTable();
    memory.all = false;
    clearNotices();
  }
  const previous = memory.space?.space_id;
  memoryListRequest++;
  memoryTopicIndex = undefined;
  memory.space = memory.topics = null;
  renderMemoryBrowser();
  window.scrollTo?.({ top: 0 });
  if (fromAll) {
    $('#memory-all-spaces').focus();
    if (!memory.spaces) return loadMemorySpaces();
    return;
  }
  [...$('#memory-spaces').querySelectorAll('button')].find(card => card.dataset.memoryKey === 'space-' + previous)?.focus();
}
function loadMemoryTopicIndex(params) {
  if (memoryTopicIndex) return memoryTopicIndex;
  // The Space API paginates Topics but has no title filter. Reuse one read across keystrokes and search pages.
  const size = 50;
  const request = (async () => {
    const topics = [];
    let total;
    for (let page = 1; total === undefined || topics.length < total; page++) {
      const result = await memoryPage('topics', params, page, size);
      if (request !== memoryTopicIndex) return [];
      total ??= result.total;
      if (result.total !== total || result.topic_detail_list.length !== Math.min(size, total - topics.length))
        throw new Error(t("Topic 列表已变化，请刷新后重试。"));
      topics.push(...result.topic_detail_list);
    }
    return topics;
  })();
  memoryTopicIndex = request;
  void request.catch(() => {
    if (memoryTopicIndex === request) memoryTopicIndex = undefined;
  });
  return request;
}

async function searchMemoryTopics(params, query, page) {
  const topics = await loadMemoryTopicIndex(params);
  const matches = topics.filter(topic => typeof topic.topic_name === 'string' && topic.topic_name.toLowerCase().includes(query));
  const size = memoryTopicPageSize, total = matches.length, pages = Math.ceil(total / size);
  const current = Math.min(page, Math.max(1, pages));
  const start = (current - 1) * size;
  return { topic_detail_list: matches.slice(start, start + size), total, current, size, pages };
}

async function loadMemoryTopics(page = memory.topics?.current ?? 1) {
  const space = memory.space;
  if (!space) return;
  const request = ++memoryListRequest;
  const current = () => request === memoryListRequest && pageName() === 'memories' && memory.space === space;
  clearNotices();
  if (!memory.topics) renderMemoryTopics(t("正在读取…"));
  attr($('#memory-topics'), 'aria-busy', 'true');
  try {
    const params = { ...memoryBindingQuery(), space_id: space.space_id }, query = memoryFilters.query;
    const result = query ? await searchMemoryTopics(params, query, page)
      : await memoryPage('topics', params, page, memoryTopicPageSize);
    if (!current()) return;
    memory.topics = result; renderMemoryTopics();
  } catch (error) {
    if (current()) {
      if (!memory.topics) renderMemoryTopics(t("读取失败，请刷新重试。"));
      notify(errorText(error.message), true);
    }
  } finally {
    if (current()) attr($('#memory-topics'), 'aria-busy', 'false');
  }
}
function memoryQuery(now = Date.now()) {
  const { time } = memoryFilters, params = memoryBindingQuery();
  if (time === 'custom') return {...params, from: memoryFilters.from, to: memoryFilters.to};
  if (time !== 'all') {
    params.to = shanghaiDay.format(now);
    params.from = time === 'week' ? shanghaiDay.format(now - 6 * 86400000) : params.to;
  }
  return params;
}
function stopTopics() {
  topicList?.pager?.stop();
  topicList?.controller.abort();
  topicList = undefined;
  memory.topics = null;
  attr($('#all-memory-topics'), 'aria-busy', 'false');
}
function topicError(list, error) {
  if (topicList !== list) return;
  if (error.status === 412 || error.status === 403) {
    clearSpaceViews();
    renderMemoryTable(t("读取失败，请刷新重试。"));
    notify(t("Space 访问权限或绑定已变更，请刷新。"), true);
    return;
  }
  if (error.code === 'TOPICS_CHANGED') {
    list.controller.abort();
    list.pager.stop();
    list.changed = true;
    notify(t("Topic 列表已变更，请刷新。"), true);
    return;
  }
  const message = error.name === 'TimeoutError' ? t("请求超时") : errorText(error.message);
  notify(error.spaceId ? t("Space {0} 第 {1} 页读取失败：{2}", error.spaceId, error.cloudPage, message) : message, true);
}
async function startTopics(refresh = false) {
  stopTopics();
  clearNotices();
  renderMemoryTable(t("正在读取…"));
  attr($('#all-memory-topics'), 'aria-busy', 'true');
  const list = topicList = { controller: new AbortController(), shown: 0 };
  const { signal } = list.controller;
  const query = memoryQuery();
  list.scope = '/api/memories/topic-scope?' + new URLSearchParams(query);
  try {
    let response;
    if (!refresh) {
      try { response = await request(list.scope, { signal }); }
      catch (error) { if (error.status !== 409 || signal.aborted) throw error; }
    }
    // Manual refresh and a missing local inventory both require one account sync.
    if (!response) {
      const { changed } = await refreshSpaceAccess(signal);
      if (changed && memory.all && pageName() === 'memories' && !topicList) return startTopics();
      if (topicList !== list) return;
      response = await request(list.scope, { signal });
    }
    const { spaces } = await response.json();
    const tag = response.headers.get('ETag');
    if (!tag || !Array.isArray(spaces)) throw new Error('Invalid Topic scope');
    const options = await getJson('/api/memories/filters', signal);
    if (topicList !== list) return;
    memoryFilters.options = options;
    renderMemoryFilters();
    list.options = { signal, headers: { 'If-Match': tag } };
    list.count = spaces.length;
    list.pager = new TopicPager(spaces, async (space_id, page, size) => {
      if (!space_id?.trim()) throw new Error('Invalid Space ID');
      const params = new URLSearchParams({ ...query, space_id, page, size });
      try {
        const response = await request('/api/memories/topics?' + params, list.options);
        return response.json();
      } catch (error) {
        // Revocation must take effect even for a speculative read behind a slow Space.
        if (error.status === 412 || error.status === 403) topicError(list, error);
        throw error;
      }
    });
    return showTopicPage(1);
  } catch (error) {
    if (topicList !== list) return;
    topicError(list, error);
    stopTopics();
    renderMemoryTable(t("读取失败，请刷新重试。"));
  }
}
// Cached rows are usable only after the server confirms the exact scope.
async function verifyTopicScope(list) {
  try {
    const response = await request(list.scope, list.options);
    if (response.status === 204) return topicList === list;
  } catch (error) {
    if (topicList !== list) return false;
    if (error.status === 403 || error.status === 412) {
      topicError(list, error);
      return false;
    }
  }
  if (topicList === list) {
    clearSpaceViews({ keepFilters: true });
    renderMemoryTable(t("读取失败，请刷新重试。"));
    notify(t("无法校验 Space 访问权限，请刷新重试。"), true);
  }
  return false;
}
async function showTopicPage(page) {
  const list = topicList;
  if (!list?.pager || list.busy || list.changed) return;
  list.busy = true;
  list.failed = undefined;
  clearNotices();
  attr($('#all-memory-topics'), 'aria-busy', 'true');
  const update = () => {
    if (topicList !== list) return;
    const data = list.pager.page(page);
    // Keep the last full page visible while looking for the first row of the next.
    const previous = memory.topics;
    memory.topics = data.topic_detail_list.length || page === 1 ? data : list.pager.page(page - 1);
    list.shown = Math.max(list.shown, (page - 1) * data.size + data.topic_detail_list.length);
    if (previous?.current === memory.topics.current && previous.topic_detail_list.length === memory.topics.topic_detail_list.length)
      renderTopicFooter();
    else renderMemoryTable(t("正在读取…"));
  };
  try {
    if (memory.topics) {
      renderTopicFooter();
      if (!await verifyTopicScope(list)) return;
    }
    update();
    await list.pager.load(page, update);
    if (topicList !== list) return;
    update();
  } catch (error) {
    if (topicList !== list) return;
    list.failed = page;
    topicError(list, error);
  } finally {
    if (topicList === list) {
      list.busy = false;
      attr($('#all-memory-topics'), 'aria-busy', 'false');
      if (memory.topics?.topic_detail_list.length) renderTopicFooter();
      else renderMemoryTable(list.failed ? t("读取失败，请重试。") : t("暂无云端 Topic"));
    }
  }
  if (topicList === list && !list.failed) void prepareNextPage(list);
}
async function prepareNextPage(list) {
  const data = memory.topics;
  if (!data || data.pages !== undefined || document.hidden || document.hasFocus?.() === false) return;
  try {
    await list.pager.prefetch(data.current + 1);
    if (topicList !== list || list.busy || memory.topics !== data) return;
    memory.topics = list.pager.page(data.current);
    renderTopicFooter();
  } catch (error) {
    if (error.code === 'TOPICS_CHANGED') {
      topicError(list, error);
      renderTopicFooter();
    }
    // Normal prefetch failures stay local. The next click retries the failed page.
  }
}
window.addEventListener('focus', async () => {
  const list = topicList;
  if (!list?.pager || list.busy || list.changed) return;
  if (await verifyTopicScope(list) && !list.busy && !list.failed) await prepareNextPage(list);
});
function renderTopicFooter() {
  const data = memory.topics, list = topicList;
  const container = clear('#all-memory-topic-pages');
  const count = $('#all-memory-topic-count');
  if (!data || !list) return setText(count, '');
  const { current, pages, total, checked } = data;
  const progress = total === undefined ? t("已加载 {0} 个 Topic", list.shown) : t("共 {0} 个 Topic", total);
  setText(count, list.busy ? joinText([progress, t("已检查 {0} / {1} 个 Space", checked, list.count)]) : progress);
  if (list.changed || (!list.failed && pages <= 1)) return;
  const bar = el('div', '', 'pagination');
  const prev = button(t("← 上一页"), () => showTopicPage(current - 1));
  const next = button(list.failed ? t("重试") : data.hasNext || pages !== undefined ? t("下一页 →") : t("继续查找"),
    () => showTopicPage(list.failed ?? current + 1));
  prev.disabled = list.busy || current <= 1;
  next.disabled = list.busy || (!list.failed && current >= pages);
  attr(prev, 'data-memory-key', 'topic-prev'); attr(next, 'data-memory-key', 'topic-next');
  bar.append(prev, el('span', pages === undefined ? t("第 {0} 页", current) : t("第 {0} / {1} 页", current, pages)), next);
  container.append(bar);
}
function openMemoryTopic(topic, trigger) {
  memoryTrigger = trigger;
  memory.topic = topic; memory.type = 'decision'; memory.entries = null; memory.pages = {};
  setText($('#memory-context'), topic.space_name || topic.space_id || '');
  setText($('#memory-entry-title'), topic.topic_name || topicId(topic));
  setText($('#memory-topic-id'), topicId(topic) || '—');
  for (const [selector, value] of [['#memory-created',topic.create_time], ['#memory-updated',topic.update_time]]) {
    setText($(selector), value && Number.isFinite(Date.parse(value)) ? formatDate(value) : '—');
  }
  const description = topic.topic_description || topic.topic_summary || '';
  renderTopicMarkdown($('#memory-summary'), new MarkdownIt({ html: false }).parse(String(description), {}));
  $('#memory-dialog').showModal(); $('#memory-entry-title').focus();
  return loadMemoryEntries();
}
async function loadMemoryEntries(page = memory.pages[memory.type] ?? 1) {
  if (!memory.topic) return;
  const request = ++memoryDetailRequest;
  const current = () => request === memoryDetailRequest && pageName() === 'memories' && $('#memory-dialog').open;
  const notice = $('#memory-detail-notice'); notice.hidden = true;
  renderMemoryEntries(t("正在读取…"));
  try {
    const result = await memoryPage('entries', { topic_id: topicId(memory.topic), type: memory.type,
      ...(memory.topic.space_id ? { space_id: memory.topic.space_id } : {}) }, page);
    if (!current()) return;
    memory.entries = result; memory.pages[memory.type] = result.current; renderMemoryEntries();
  } catch (error) {
    if (current()) {
      setText(notice, errorText(error.message)); notice.hidden = false;
      renderMemoryEntries(t("读取失败，请刷新重试。"));
    }
  }
}
function memoryPagination(selector, data, callback) {
  const container = clear(selector);
  if (!data || data.pages <= 1) return;
  const bar = el('div', '', 'pagination');
  const prev = button(t("← 上一页"), () => callback(data.current - 1)), next = button(t("下一页 →"), () => callback(data.current + 1));
  prev.disabled = data.current <= 1; next.disabled = data.current >= data.pages;
  attr(prev, 'data-memory-key', selector + '-prev'); attr(next, 'data-memory-key', selector + '-next');
  bar.append(prev, el('span', t("第 {0} / {1} 页", data.current, data.pages)), next); container.append(bar);
}
function renderMemoryBrowser(placeholder) {
  const browsing = memory.all || !!memory.space;
  $('#memory-space-view').hidden = browsing;
  $('#memory-topic-view').hidden = !browsing;
  $('#memory-single-view').hidden = memory.all;
  $('#memory-all-view').hidden = !memory.all;
  const bindings = clear('#memory-space-binding-control');
  if (memory.all) {
    setText($('#memory-space-title'), t("全部话题"));
    renderMemoryTable(placeholder);
  } else if (memory.space) {
    setText($('#memory-space-title'), memory.space.space_name || memory.space.space_id);
    renderMemorySpaceBindings(bindings, memory.space.space_id);
    renderMemoryTopics(placeholder);
  } else {
    clear('#memory-topics');
    renderMemorySpaces(placeholder);
  }
}

function renderMemorySpaceBindings(container, spaceId) {
  const { projects, space_bindings = [] } = memoryFilters.options;
  const bindings = space_bindings.filter(binding => binding.space_id === spaceId);
  if (!bindings.length) {
    container.append(el('p', t("本机暂无绑定"), 'hint'));
    return;
  }
  const trigger = el('button', '', 'text-button memory-binding-toggle');
  trigger.type = 'button';
  attr(trigger, 'popovertarget', 'memory-space-bindings');
  const panel = el('section', '', 'dropdown-surface memory-space-bindings');
  panel.id = 'memory-space-bindings';
  attr(panel, 'popover', 'auto');
  attr(panel, 'aria-labelledby', 'memory-space-bindings-title');
  const heading = el('h3', t("本机绑定")), list = el('ul');
  heading.id = 'memory-space-bindings-title';
  const projectsById = new Map(projects.map(project => [project.id, project]));
  const names = new Set();
  for (const { agent_type, project_id } of bindings) {
    const project = projectsById.get(project_id), row = el('li');
    const name = memoryAgentName(agent_type);
    names.add(name);
    row.append(el('strong', name));
    if (project?.name && project.name !== workingDirectoryName(project.root)) row.append(el('span', project.name));
    row.append(project?.root ? el('code', project.root, 'memory-binding-path')
      : el('span', t("未记录工作目录"), 'memory-binding-path'));
    list.append(row);
  }
  trigger.append(el('span', t("本机绑定")), el('span', [...names].join(' · '), 'memory-binding-agents'));
  panel.append(heading, list);
  container.append(trigger, panel);
}

function renderMemoryTable(placeholder = t("暂无云端 Topic")) {
  const focusKey = document.activeElement?.dataset?.memoryKey;
  const list = clear('#all-memory-topics');
  const groups = new Map();
  for (const item of memory.topics?.topic_detail_list ?? []) {
    const spaceId = item.space_id || item;
    if (!groups.has(spaceId)) groups.set(spaceId, []);
    groups.get(spaceId).push(item);
  }
  for (const group of groups.values()) {
    const first = group[0], space = el('td');
    attr(space, 'rowspan', String(group.length));
    space.append(el('strong', first.space_name || first.space_id || '—'));
    for (const root of first.project_roots ?? []) space.append(el('small', root, 'memory-project-root'));
    if (!first.project_roots?.length) space.append(el('small', t("未绑定项目"), 'memory-project-root'));
    for (const item of group) {
      const row = el('tr'), title = el('td');
      if (item === first) row.append(space);
      const opener = el('button', item.topic_name || topicId(item), 'memory-topic-link');
      opener.type = 'button'; attr(opener, 'aria-haspopup', 'dialog');
      attr(opener, 'data-memory-key', 'topic-' + item.space_id + '/' + topicId(item));
      opener.addEventListener('click', () => openMemoryTopic(item, opener));
      title.append(opener); row.append(title, el('td', typeof item.topic_summary === 'string' && item.topic_summary.trim() ? item.topic_summary : '—')); list.append(row);
    }
  }
  if (!list.children.length) {
    const row = el('tr'), cell = el('td', placeholder, 'empty');
    attr(cell, 'colspan', '3'); row.append(cell); list.append(row);
  }
  renderTopicFooter();
  if (focusKey) [...document.querySelectorAll('[data-memory-key]')].find(item => item.dataset.memoryKey === focusKey)?.focus({preventScroll:true});
}
function renderMemorySpaces(placeholder) {
  const list = clear('#memory-spaces'), spaces = visibleMemorySpaces();
  const projects = new Map(memoryFilters.options.projects.map(project => [project.id, project]));
  const roots = new Map();
  for (const binding of spaceBindingsForFilters()) {
    const project = projects.get(binding.project_id);
    if (!project?.root) continue;
    if (!roots.has(binding.space_id)) roots.set(binding.space_id, new Set());
    roots.get(binding.space_id).add(project.root);
  }
  for (const space of spaces) {
    const card = button('', () => openMemorySpace(space), 'memory-card');
    const arrow = el('span', '→', 'memory-card-arrow'); attr(arrow, 'aria-hidden', 'true');
    card.append(el('strong', space.space_name || space.space_id, 'memory-card-name'), arrow);
    for (const root of roots.get(space.space_id) ?? []) card.append(el('small', root, 'memory-project-root'));
    attr(card, 'data-memory-key', 'space-' + space.space_id);
    list.append(card);
  }
  if (!spaces.length) empty(list, placeholder ?? t(memoryFilters.agent || memoryFilters.project ? "没有符合筛选条件的 Space" : "暂无可查看的 Space"));
}

function renderMemoryTopics(placeholder = t(memoryFilters.query ? "没有匹配的 Topic" : "暂无云端 Topic")) {
  const focusKey = document.activeElement?.dataset?.memoryKey;
  const list = clear('#memory-topics');
  for (const item of memory.topics?.topic_detail_list ?? []) {
    const topic = { ...item, space_id: memory.space.space_id, space_name: memory.space.space_name };
    const card = el('button', '', 'memory-card memory-topic-card');
    card.type = 'button'; attr(card, 'aria-haspopup', 'dialog');
    attr(card, 'data-memory-key', 'topic-' + topic.space_id + '/' + topicId(topic));
    card.addEventListener('click', () => openMemoryTopic(topic, card));
    card.append(el('strong', topic.topic_name || topicId(topic), 'memory-card-name'));
    if (typeof topic.topic_summary === 'string' && topic.topic_summary.trim())
      card.append(el('span', topic.topic_summary, 'memory-card-summary'));
    if (topic.update_time && Number.isFinite(Date.parse(topic.update_time)))
      card.append(el('small', t("更新于 {0}", formatDate(topic.update_time)), 'memory-card-updated'));
    list.append(card);
  }
  if (!list.children.length) empty(list, placeholder);
  setText($('#memory-topic-count'), memory.topics ? t("共 {0} 个 Topic", memory.topics.total) : '');
  memoryPagination('#memory-topic-pages', memory.topics, loadMemoryTopics);
  if (focusKey) [...document.querySelectorAll('[data-memory-key]')].find(item => item.dataset.memoryKey === focusKey)?.focus({preventScroll:true});
}
const memoryFieldLabels = {
  id: '记录 ID', content: '正文', time: '时间', chat_time: '消息时间', user_ids: '成员 ID', user_labels: '成员名称',
  reason: '变更原因', quote: '引用原文', conversation_id: '会话 ID', message_id: '消息 ID', task_intent: '任务意图',
  lifecycle: '生命周期', exp_status: '经验状态', confidence: '置信度', version: '版本', problem: '问题',
  task: '任务意图', apply_conditions: '适用条件', failed_attempt: '失败尝试', apply_steps: '应用步骤', why: '原因或取舍', validation: '验证原话', anchors: '关联位置',
  segment_id: '片段 ID', role_id: '角色 ID', signal: '证据信号', action: '动作', quality_score: '质量评分',
  type: '类型', role: '角色', injected: '是否注入',
};
function memoryValueText(value) {
  if (value == null) return '';
  if (Array.isArray(value)) return value.map(memoryValueText).filter(Boolean).join('\n');
  if (typeof value === 'object') {
    return Object.entries(value).map(([key, item]) => {
      const text = memoryValueText(item);
      return text ? key + ' · ' + text : '';
    }).filter(Boolean).join('\n');
  }
  return String(value);
}
function memoryFields(container, record, keys) {
  const rows = [];
  for (const key of keys) {
    const value = record[key], text = memoryValueText(value);
    if (!text) continue;
    const label = Object.hasOwn(memoryFieldLabels, key) ? t(memoryFieldLabels[key]) : key;
    const isDate = (key === 'time' || key === 'chat_time') && typeof value === 'string' && Number.isFinite(Date.parse(value));
    rows.push([label, isDate ? formatDate(value) : text]);
  }
  if (rows.length) info(container, rows);
}
function memorySection(container, title, value, renderRecord) {
  const records = (Array.isArray(value) ? value : [value]).filter(item => memoryValueText(item));
  if (!records.length) return;
  const section = el('details', '', 'memory-section');
  section.append(el('summary', records.length > 1 ? t("{0}（{1}）", title, records.length) : title));
  for (const record of records) {
    const part = el('div', '', 'memory-section-item');
    if (record && typeof record === 'object' && !Array.isArray(record)) renderRecord(part, record);
    else part.append(el('p', memoryValueText(record)));
    section.append(part);
  }
  container.append(section);
}
function memoryEvidence(container, title, sources) {
  memorySection(container, title, sources, (part, source) => memoryFields(part, source, Object.keys(source)));
}
function decisionVersion(part, record) {
  const content = memoryValueText(record.content);
  if (content) part.append(el('p', content));
  memoryFields(part, { ...record, time:record.time ?? record.chat_time, user_ids:record.user_ids ?? record.user_id }, ['time','user_ids','reason']);
  memoryEvidence(part, t("原始来源"), record.source ?? record.sources);
  memoryEvidence(part, t("变更来源"), record.change_source);
}

function experienceSteps(method) {
  if (Array.isArray(method)) return method.map(memoryValueText).filter(step => step.trim());
  const lines = memoryValueText(method).trim().split(/\r?\n/).filter(line => line.trim());
  if (lines.length < 2) return [];
  const steps = lines.map(line => /^(\d+)(?:[.)][ \t]+|[、）][ \t]*)(\S.*)$/.exec(line.trim()));
  return steps.every((step, index) => step?.[1] === String(index + 1)) ? steps.map(step => step[2]) : [];
}

let experienceValidationId = 0;
function experienceValidation(text) {
  const section = el('section', '', 'experience-section experience-validation-section');
  const heading = el('div', '', 'experience-validation-heading');
  const quote = el('blockquote', '', 'experience-validation');
  const content = el('div', text, 'experience-validation-text');
  content.id = `experience-validation-${++experienceValidationId}`;
  attr(content, 'data-expanded', 'false');
  const toggle = el('button', t("展开全文"), 'text-button experience-validation-toggle');
  toggle.type = 'button'; toggle.hidden = true;
  attr(toggle, 'aria-expanded', 'false'); attr(toggle, 'aria-controls', content.id);
  toggle.addEventListener('click', () => {
    const expanded = toggle.getAttribute('aria-expanded') !== 'true';
    attr(toggle, 'aria-expanded', String(expanded)); attr(content, 'data-expanded', String(expanded));
    setText(toggle, expanded ? t("收起") : t("展开全文"));
  });
  heading.append(el('h4', t("验证原话")), toggle); quote.append(content); section.append(heading, quote);
  return section;
}
function updateExperienceValidationToggles() {
  for (const section of $('#memory-entries').querySelectorAll('.experience-validation-section')) {
    const text = section.querySelector('.experience-validation-text'), toggle = section.querySelector('.experience-validation-toggle');
    toggle.hidden = toggle.getAttribute('aria-expanded') !== 'true' && text.scrollHeight <= text.clientHeight;
  }
}

function renderMemoryExperience(article, record) {
  const fields = { ...record, ...record.card };
  const first = (...values) => values.find(value => memoryValueText(value).trim());
  const title = memoryValueText(first(fields.task_intent, record.task_intent, fields.task));
  const statuses = {
    verified: ['verified', t("已验证")],
    candidate: ['unverified', t("待验证")],
    failed_attempt: ['failed', t("尝试失败")],
  };
  const status = Object.hasOwn(statuses, record.exp_status) ? statuses[record.exp_status] : undefined;
  const context = el('div', '', 'experience-context');
  if (title || status) {
    const heading = el('div', '', 'experience-heading');
    if (title) heading.append(el('h3', title));
    if (status) heading.append(badge(...status));
    context.append(heading);
  }
  const contextRows = [
    [t("问题"), fields.problem],
    [t("适用条件"), first(fields.technical_context, fields.apply_conditions)],
    [t("失败尝试"), first(fields.failed_shape, fields.failed_attempt)],
  ].map(([label, value]) => [label, memoryValueText(value)]).filter(([, text]) => text.trim());
  if (contextRows.length) info(context, contextRows);
  if (context.children.length) article.append(context);

  const appendSection = (title, content) => {
    const section = el('section', '', 'experience-section');
    section.append(el('h4', title), content);
    article.append(section);
  };
  const method = first(fields.principle, fields.apply_steps);
  if (method) {
    const steps = experienceSteps(method);
    if (steps.length) {
      const list = el('ol', '', 'experience-steps');
      for (const step of steps) list.append(el('li', step));
      appendSection(t("应用步骤"), list);
    } else appendSection(t("做法"), el('p', memoryValueText(method)));
  } else {
    const content = memoryValueText(record.content);
    if (content.trim() && content !== title) article.append(el('p', content, 'memory-entry-content'));
  }
  const rationale = memoryValueText(fields.why);
  if (rationale.trim()) appendSection(t("原因或取舍"), el('p', rationale));
  const validation = memoryValueText(fields.validation);
  if (validation.trim()) article.append(experienceValidation(validation));

  const anchors = (Array.isArray(fields.anchors) ? fields.anchors : [fields.anchors]).map(memoryValueText).filter(anchor => anchor.trim());
  if (anchors.length) {
    const list = el('ul', '', 'experience-anchors');
    for (const anchor of anchors) list.append(el('li', anchor, 'mono'));
    appendSection(t("关联位置"), list);
  }

  memoryEvidence(article, t("证据来源"), record.sources ?? record.source);
  const metadata = el('details', '', 'memory-section experience-metadata');
  metadata.append(el('summary', t("记录信息")));
  memoryFields(metadata, record, ['id','time','user_ids','lifecycle', ...(status ? [] : ['exp_status']), 'confidence','version']);
  if (metadata.children.length > 1) article.append(metadata);
}

function memoryEntryDetail(item, kind) {
  const article = el('article', '', kind === 'experience' ? 'memory-entry memory-experience' : 'memory-entry');
  if (item == null || typeof item !== 'object' || Array.isArray(item)) {
    article.append(el('p', memoryValueText(item)));
    return article;
  }
  const record = { ...item.extra, ...item, time:item.time ?? item.chat_time, user_ids:item.user_ids ?? item.user_id };
  if (kind === 'experience') {
    renderMemoryExperience(article, record);
    return article;
  }
  const content = memoryValueText(record.content);
  if (content) article.append(el('p', content, 'memory-entry-content'));
  const common = ['id','time','user_ids'];
  if (kind === 'decision') {
    memoryFields(article, record, [...common,'user_labels']);
    memoryEvidence(article, t("原始来源"), record.source ?? record.sources);
    memorySection(article, t("决策历史"), record.history, decisionVersion);
    memorySection(article, t("冲突记录"), record.conflicts, decisionVersion);
  } else {
    memoryFields(article, record, common);
  }
  return article;
}
function renderMemoryEntries(placeholder = t("该分类暂无记录")) {
  const focusKey = document.activeElement?.dataset?.memoryKey;
  const types = clear('#memory-types'), entries = clear('#memory-entries');
  for (const [type, label] of Object.entries(memoryTypes)) {
    const tab = button(label, () => {
      if (type !== memory.type) { memory.type = type; memory.entries = null; }
      return loadMemoryEntries();
    }, 'memory-type');
    attr(tab, 'aria-pressed', String(type === memory.type)); attr(tab, 'data-memory-key', 'type-' + type); types.append(tab);
  }
  for (const item of memory.entries?.entry_detail_list ?? []) {
    entries.append(memoryEntryDetail(item, memory.type));
  }
  if (!memory.entries?.entry_detail_list.length) empty(entries, placeholder);
  memoryPagination('#memory-entry-pages', memory.entries, loadMemoryEntries);
  updateExperienceValidationToggles();
  if (focusKey) [...document.querySelectorAll('[data-memory-key]')].find(item => item.dataset.memoryKey === focusKey)?.focus({preventScroll:true});
}

function renderOverview() {
  const metrics = clear('#metrics');
  const { active, pending } = state.counts;
  for (const [title, value, helpId, helpText] of [
    [t("已启用绑定"), active],
    [t("采集会话"), state.counts.sessions],
    [t("待上传批次"), pending, 'pending-batches-help', t("会话消息按批上传。这里是正在排队的批次数，通常无需操作。")],
  ]) {
    const card = el('section', '', 'metric'), label = el('p', '', 'metric-label');
    label.append(el('span', title));
    card.append(label, el('div', value.toLocaleString('en-US'), 'number'));
    if (helpId) {
      const button = el('button', '?', 'metric-help-toggle'), help = el('p', helpText, 'metric-help-text');
      button.type = 'button';
      attr(button, 'aria-label', t("{0}说明", title));
      attr(button, 'aria-controls', helpId);
      attr(button, 'aria-expanded', 'false');
      help.id = helpId;
      help.hidden = true;
      button.addEventListener('click', () => {
        help.hidden = !help.hidden;
        attr(button, 'aria-expanded', String(!help.hidden));
      });
      label.append(button);
      card.append(help);
    }
    metrics.append(card);
  }
  const stopped = state.captureCapacity?.status === 'stopped';
  setText($('#local-status'), stopped ? t("采集已暂停") : t("运行正常"));
  attr($('#local-status'), 'title', stopped ? t("存储容量不足，已暂停新增采集") : '');
  $('#local-status').className = stopped ? 'warning' : '';
  setText($('#connection'), config.connectionConfigured ? t("已配置") : t("待配置"));
  $('#connection').className = config.connectionConfigured ? '' : 'warning';

  const recent = clear('#recent-sessions'), rows = new Map();
  for (const group of projectSessionGroups(state)) {
    for (const session of group.sessions) rows.set(session.id, { session, project: group.name });
  }
  for (const id of state.recent) {
    const item = rows.get(id);
    if (!item) continue;
    const { session, project } = item;
    const row = button('', () => openSession(id), 'recent-session-link');
    const title = sessionTitle(session), source = joinText([agentName(session.agentType), project].filter(Boolean));
    attr(row, 'title', joinText([title, source]));
    const arrow = el('span', '→', 'recent-arrow');
    attr(arrow, 'aria-hidden', true);
    row.append(el('strong', title), el('small', source), el('span', t("{0} 轮", Number(session.turnCount) || 0), 'recent-turns'),
      recentTime(sessionUpdatedAt(session)), arrow);
    recent.append(row);
  }
  if (!recent.children.length) empty(recent, t("暂无会话"));
}
function recentTime(value) {
  const date = new Date(value ?? NaN);
  if (!Number.isFinite(date.getTime())) return el('time', '—');
  const today = new Date(), yesterday = new Date(today);
  yesterday.setDate(today.getDate() - 1);
  const day = localDay(date);
  const label = day === localDay(today) ? t("今天") : day === localDay(yesterday) ? t("昨天") : day;
  const time = el('time', joinText([label, date.toTimeString().slice(0, 5)], ' '));
  attr(time, 'datetime', date.toISOString());
  attr(time, 'title', dateText(date));
  return time;
}
function renderProjects() {
  const select = $('#project-form select[name="agentType"]'), selected = select.value;
  select.replaceChildren();
  const placeholder = el('option', t("选择 Agent")); placeholder.value = ''; select.append(placeholder);
  const agents = new Map(adapters.filter(agent => agent.installed).map(agent => [agent.agentId, agentDisplayName(agent.agentId, agent.name)]));
  for (const [agentType, name] of agents) { const option = el('option', name); option.value = agentType; select.append(option); }
  setSelectValue(select, agents.has(selected) ? selected : '');
  const report = pageNotifier();
  const loading = loadProjectOptions().catch(error => report(errorText(error.message), true));
  renderBindings();
  if (projectSpaceMode === 'bind') { renderBindingSpaces(); void loadBindingSpaces(); }
  return loading;
}
function renderBindings(page = bindingPage) {
  const list = clear('#project-list'), agent = $('#binding-agent');
  const available = (state.bindings ?? []).filter(scope => scope.configured !== false && scope.spaceIds?.length);
  const agents = new Set(available.map(scope => scope.agentType).filter(Boolean));
  const agentType = agent.value;
  setFilterOptions(agent, t("全部 Agent"), Array.from(agents, id => [id, agentName(id)]), agentType);
  const bindings = available.filter(scope =>
    (!agentType || scope.agentType === agentType) &&
    (!bindingQuery || scope.name?.toLowerCase().includes(bindingQuery) ||
      workingDirectoryName(scope.root).toLowerCase().includes(bindingQuery)));
  const pages = Math.max(1, Math.ceil(bindings.length / bindingPageSize));
  bindingPage = Math.min(page, pages);
  const start = (bindingPage - 1) * bindingPageSize;
  if (bindings.length) list.append(projectBindingTable(bindings.slice(start, start + bindingPageSize), adapters, openProjectSpaces));
  else empty(list, available.length ? t("没有匹配的绑定关系") : t("暂无绑定关系"));
  memoryPagination('#binding-pages', { current: bindingPage, pages }, next => {
    renderBindings(next);
    $('#binding-filters').scrollIntoView?.({ block: 'nearest' });
  });
}
function openProjectSpaces(project, trigger) {
  const dialog = el('dialog', '', 'space-detail-dialog'), header = el('header', '', 'space-detail-header');
  attr(dialog, 'aria-labelledby', 'space-detail-title');
  const heading = el('div'), title = el('h2', t("已绑定 Space"));
  title.id = 'space-detail-title'; title.tabIndex = -1;
  heading.append(title, el('p', `${project.name} · ${agentName(project.agentType)}`, 'hint'));
  const close = button('×', () => dialog.close(), 'text-button drawer-close');
  attr(close, 'aria-label', t("关闭")); attr(close, 'title', t("关闭"));
  const body = el('div', '', 'space-detail-body'), notice = el('p', '', 'notice'); notice.hidden = true; attr(notice, 'role', 'status'); attr(notice, 'aria-live', 'polite');
  header.append(heading, close); dialog.append(header, body);
  let spaces = [], active = true;
  const showNotice = (message, error = false) => { setText(notice, errorText(message)); notice.hidden = false; notice.className = error ? 'notice error' : 'notice'; };
  const unbindHint = project.agentType === 'workbuddy' && project.projectId?.startsWith('workbuddy-scope:')
    ? t("解绑只影响当前 WorkBuddy 项目或分组。")
    : project.agentType === 'antigravity-app' ? t("解绑只影响当前 Antigravity 项目。")
      : project.agentType === 'codex-cli' ? t("解绑只影响当前 ChatGPT 项目。") : t("解绑会同步影响同目录下共享绑定的 Agent。");
  heading.append(el('p', unbindHint, 'hint'));
  const copySpace = async spaceId => {
    try { await navigator.clipboard.writeText(spaceId); showNotice(t("Space ID 已复制。")); }
    catch { showNotice(t("复制失败，请手动选择 Space ID 复制。"), true); }
  };
  const unbindSpace = async spaceId => {
    try {
      await api('/api/bind', { objectId: project.id, spaceId }, 'DELETE');
      spaces = spaces.filter(space => space.spaceId !== spaceId);
      if (active) { renderSpaces(); showNotice(t("已解除该 Space 的绑定。")); }
      await reload();
      if (active) (body.querySelector('.space-icon-button') ?? close).focus();
    } catch (error) { if (active) showNotice(errorText(error.message), true); }
  };
  function renderSpaces() {
    body.replaceChildren(); body.append(notice);
    setText(title, t("已绑定 {0} 个 Space", spaces.length));
    if (spaces.length) {
      const list = el('ul', '', 'space-binding-list');
      for (const space of spaces) list.append(spaceBindingItem(space, copySpace, unbindSpace));
      body.append(list);
    } else body.append(el('p', t("暂无绑定的 Space。"), 'empty'));
  }
  body.append(el('p', t("正在读取 Space 列表…"), 'hint'));
  dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
  dialog.addEventListener('close', () => {
    active = false; dialog.remove();
    const current = [...document.querySelectorAll('.space-list-open')].find(button => button.getAttribute('data-scope-id') === project.id);
    (trigger?.isConnected ? trigger : current)?.focus();
  }, { once: true });
  document.body.append(dialog); dialog.showModal(); title.focus();
  api(`/api/projects/${encodeURIComponent(project.id)}/spaces`).then(result => { if (active) { spaces = result; renderSpaces(); } }).catch(error => {
    if (active) { body.replaceChildren(notice); showNotice(errorText(error.message), true); }
  });
}
function namedOption(value, name, detail, separator = '') {
  const option = el('option', detail ? joinText([name, detail], separator) : name);
  option.value = value;
  attr(option, 'data-option-name', name);
  attr(option, 'data-option-detail', detail);
  return option;
}
function projectOptionKey(project) { return project.hostProjectId ?? project.workspaceKey ?? project.root; }
function projectPickerCopy(agentType) {
  if (['codex-cli','antigravity-app','doubao-work'].includes(agentType))
    return { label: t("项目"), select: t("选择项目"), empty: t("未发现项目") };
  if (agentType === 'workbuddy')
    return { label: t("项目、分组或工作目录"), select: t("选择工作区"), empty: t("未发现工作区") };
  if (['grok-build', 'cursor-cli'].includes(agentType))
    return { label: t("工作区"), select: t("选择工作区"), empty: t("未发现工作区") };
  return { label: t("工作目录"), select: t("选择工作目录"), empty: t("未发现工作目录") };
}
function displayProjectOptions(agentType, projects) {
  const form = $('#project-form'), selected = projectSelections.get(agentType);
  const bindings = (state.bindings ?? []).filter(scope => scope.agentType === agentType);
  projectOptions = projects.map(project => {
    const binding = bindings.find(scope => project.hostProjectId ? scope.projectId === project.id
      : scope.root === project.root && !scope.projectId?.startsWith('workbuddy-scope:'));
    if (!binding || project.workspaceFile || project.bindingUnavailable) return project;
    const bindingStatus = binding.spaceIds.length ? 'bound' : binding.bindingStatus ?? project.bindingStatus ?? 'unbound';
    return { ...project, spaceIds: binding.spaceIds, bindingStatus };
  });
  const copy = projectPickerCopy(agentType);
  setText($('#project-picker-label'), copy.label);
  const options = [el('option', !agentType ? t("先选择 Agent") : projects.length ? copy.select : projectCache.has(agentType) ? copy.empty : t("正在读取项目…"))];
  options[0].value = '';
  for (const project of projectOptions) {
    const location = agentType === 'workbuddy' && project.hostProjectId
      ? t(project.hostProjectId.startsWith('group:') ? "分组" : "项目")
      : project.root || t(project.bindingUnavailable === 'multiple-directories' ? "多个工作目录" : "无本地路径");
    const detail = t(' · {0}{1}', location, project.spaceIds?.length ? t('（已绑定）') : '');
    options.push(namedOption(projectOptionKey(project), project.name, detail));
  }
  const select = form.elements.root;
  // An ordinary redraw must not clear the list or interrupt the current selection.
  if (select.children.length !== options.length || options.some((option, index) => option.value !== select.children[index]?.value || option.textContent !== select.children[index]?.textContent))
    select.replaceChildren(...options);
  select.disabled = !projectOptions.length;
  setSelectValue(select, projectOptions.some(project => projectOptionKey(project) === selected) ? selected : '');
  updateProjectSelection();
}
async function loadProjectOptions(refresh = false) {
  const form = $('#project-form'), agentType = form.elements.agentType.value;
  if (projectAgent) projectSelections.set(projectAgent, form.elements.root.value);
  const switched = agentType !== projectAgent;
  if (switched) {
    if (recoveredSpace) setSelectValue(form.elements.spaceId, '');
    recoveredSpace = undefined;
    form.elements.spaceName.value = '';
    if (projectSpaceMode === 'bind') renderBindingSpaces();
  }
  projectAgent = agentType;
  const request = ++projectLoad;
  displayProjectOptions(agentType, projectCache.get(agentType) ?? []);
  if (!agentType || (!switched && !refresh && projectCache.has(agentType))) return;
  try {
    let loading = projectRequests.get(agentType);
    if (!loading) {
      loading = api(`/api/projects?agentType=${encodeURIComponent(agentType)}${refresh ? '&refresh=1' : ''}`)
        .then(projects => { if (projectRequests.get(agentType) === loading) projectCache.set(agentType, projects); return projects; })
        .finally(() => { if (projectRequests.get(agentType) === loading) projectRequests.delete(agentType); });
      projectRequests.set(agentType, loading);
    }
    const projects = await loading;
    if (request !== projectLoad || form.elements.agentType.value !== agentType) return;
    projectSelections.set(agentType, form.elements.root.value || projectSelections.get(agentType));
    displayProjectOptions(agentType, projects);
  } catch (error) {
    if (request === projectLoad) {
      if (!projectCache.has(agentType)) setText(form.elements.root.children[0], t("读取失败，请重新选择 Agent 或刷新"));
      throw error;
    }
  }
}
function bindingSpaceChoices() {
  const spaces = bindingSpaces ?? [];
  return recoveredSpace && !spaces.some(space => space.space_id === recoveredSpace.space_id) ? [...spaces, recoveredSpace] : spaces;
}
function renderBindingSpaces() {
  const select = $('#project-form').elements.spaceId, selected = select.value;
  const spaces = bindingSpaceChoices();
  const label = spaces.length ? t("选择 Space") : bindingSpacesRequest ? t("正在读取 Space 列表…")
    : bindingSpacesFailed ? t("Space 列表读取失败，请点击刷新。") : !config.connectionConfigured ? t("待配置云连接")
      : bindingSpaces ? t("暂无可用 Space") : t("选择 Space");
  const placeholder = el('option', label); placeholder.value = '';
  const options = spaces.map(space => namedOption(space.space_id, space.space_name || t("未命名 Space"), ` · ${space.space_id}`));
  select.replaceChildren(placeholder, ...options);
  setSelectValue(select, spaces.some(space => space.space_id === selected) ? selected : '');
  updateProjectSelection();
}
function loadBindingSpaces() {
  if (bindingSpacesRequest) return bindingSpacesRequest;
  if (bindingSpaces || !config.connectionConfigured) return;
  const request = api('/api/memories/spaces').then(({ list }) => {
    if (bindingSpacesRequest !== request) return;
    bindingSpaces = list;
    bindingSpacesFailed = false;
  }, () => {
    if (bindingSpacesRequest === request) bindingSpacesFailed = true;
  }).finally(() => {
    if (bindingSpacesRequest !== request) return;
    bindingSpacesRequest = undefined;
    renderBindingSpaces();
  });
  bindingSpacesRequest = request;
  renderBindingSpaces();
  return request;
}
function setProjectSpaceMode(mode) {
  if (projectSaving) return;
  projectSpaceMode = mode;
  const create = mode === 'create';
  $('#space-create-field').hidden = !create;
  $('#space-bind-field').hidden = create;
  for (const [id, active] of [['#space-mode-create', create], ['#space-mode-bind', !create]]) {
    attr($(id), 'aria-selected', String(active));
    $(id).tabIndex = active ? 0 : -1;
  }
  attr($('#project-space-panel'), 'aria-labelledby', create ? 'space-mode-create' : 'space-mode-bind');
  updateProjectSelection();
  if (!create) { renderBindingSpaces(); return loadBindingSpaces(); }
}
function projectSpaceBlocked(project) {
  return !!project?.workspaceFile || !!project?.bindingUnavailable || ['creating', 'other-connection'].includes(project?.bindingStatus);
}
function updateProjectSelection() {
  const form = $('#project-form'), project = projectOptions.find(project => projectOptionKey(project) === form.elements.root.value);
  const blocked = projectSpaceBlocked(project);
  const create = projectSpaceMode === 'create';
  form.elements.agentType.disabled = projectSaving;
  form.elements.root.disabled = projectSaving || !projectOptions.length;
  form.elements.spaceName.disabled = projectSaving || !project || !!blocked || !create;
  const spaces = bindingSpaceChoices();
  form.elements.spaceId.disabled = projectSaving || create || !!blocked || !spaces.length;
  form.elements.spaceName.required = false;
  form.elements.spaceId.required = !create;
  for (const id of ['#space-mode-create', '#space-mode-bind']) $(id).disabled = projectSaving;
  form.querySelector('button[type="submit"]').disabled = projectSaving || !project || !!blocked
    || !create && !spaces.some(space => space.space_id === form.elements.spaceId.value);
  setText($('#project-submit-label'), projectSaving ? create ? t("正在创建…") : t("正在绑定…") : create ? t("新建并绑定") : t("绑定 Space"));
  const help = project?.workspaceFile ? t("此工作区无法按单个目录绑定 Space。请在宿主里选择单目录工作区。") : {
    'no-directory': t("此项目还没有可绑定的工作目录。"),
    'multiple-directories': t("此项目包含多个工作目录，暂不支持整体绑定 Space。"),
    'shared-directory': t("此项目与其他项目共用工作目录，暂不支持单独绑定 Space。"),
    'other-connection': t("该项目关联了其他云连接，请切回原连接管理绑定。"),
    creating: t("云端正在创建 Space，请稍后重试。"),
  }[project?.bindingUnavailable ?? project?.bindingStatus];
  setText($('#project-space-help'), help);
  $('#project-space-help').hidden = !help;
  attr(form.elements.spaceName, 'placeholder', project?.hostProjectId || ['codex-cli','antigravity-app'].includes(form.elements.agentType.value)
    ? t("留空使用项目名称") : t("留空使用项目文件夹名"));
}
function projectSpaceLimitReached(input) {
  const project = projectOptions.find(project => projectOptionKey(project) === (input.hostProjectId ?? input.workspaceKey ?? input.root));
  const binding = state.bindings.find(scope => scope.agentType === input.agentType &&
    (input.hostProjectId ? scope.projectId === project?.id
      : scope.root === input.root && !scope.projectId?.startsWith('workbuddy-scope:')));
  if (binding?.spaceIds.length >= 20 && !binding.spaceIds.includes(input.spaceId)) {
    window.alert(String(t("单个项目绑定空间不能超过20个")));
    return true;
  }
  return false;
}
async function saveProjectBinding(input) {
  if (projectSaving) return;
  if (projectSpaceLimitReached(input)) {
    if ($('#space-create-dialog').open) $('#space-create-dialog').close();
    return;
  }
  const report = pageNotifier();
  projectSaving = true;
  updateProjectSelection();
  const dialog = $('#space-create-dialog');
  $('#space-create-confirm').disabled = true;
  $('#space-create-cancel').disabled = true;
  setText($('#space-create-confirm'), t("正在创建…"));
  try {
    const result = await api('/api/projects', input);
    // Creation is already committed; a failed refresh must not offer to create again.
    if (dialog.open) dialog.close();
    const form = $('#project-form');
    if (input.spaceName !== undefined) form.elements.spaceName.value = '';
    else { recoveredSpace = undefined; setSelectValue(form.elements.spaceId, ''); renderBindingSpaces(); }
    report(input.spaceName !== undefined
      ? result.spaceName ? t("Space“{0}”已创建并绑定，项目路径：{1}。", result.spaceName, result.root || input.root) : t("Space 已创建并绑定，已保存到本地。")
      : t("项目与 Space 已绑定并保存到本地。"));
    void reload().catch(error => {
      if (!projectSaving) report(t("Space 已绑定并保存到本地，但刷新失败：{0}，请点击刷新查看。", errorText(error.message)), true);
    });
  } catch (error) {
    if (dialog.open) dialog.close();
    if (error.message.includes('单个项目绑定空间不能超过20个')) window.alert(String(t("单个项目绑定空间不能超过20个")));
    if (error.spaceId) {
      projectSaving = false;
      recoveredSpace = { space_id: error.spaceId, space_name: input.spaceName?.trim() };
      setProjectSpaceMode('bind');
      setSelectValue($('#project-form').elements.spaceId, error.spaceId);
      report(t("Space 已创建，但未完成绑定：{0}。已保留 Space ID：{1}，请核对云连接后使用“绑定 Space”，不要重复创建。", errorText(error.message), error.spaceId), true);
    } else report(errorText(error.message), true);
  } finally {
    projectSaving = false;
    pendingProjectBinding = undefined;
    $('#space-create-confirm').disabled = false;
    $('#space-create-cancel').disabled = false;
    setText($('#space-create-confirm'), t("确认新建并绑定"));
    updateProjectSelection();
    const form = $('#project-form'), submit = form.querySelector('button[type="submit"]');
    if (submit.disabled && projectSpaceMode === 'bind') focusSelect(form.elements.spaceId);
    else (submit.disabled ? form.elements.spaceName : submit).focus();
  }
}
function traceDate(value) { return value ? formatDate(value) : t("原始时间缺失"); }
function traceAgent() { return $('#session-filters select[name="agent"]').value; }
function agentName(id) { return agentDisplayName(id, adapters.find(agent => agent.agentId === id || agent.id === id)?.name); }
function resetTraceSearch() {
  traceTime = 'all'; traceDates = { from: '', to: '' };
  setSelectValue($('#trace-time'), 'all');
  $('#trace-search').value = ''; $('#trace-project-search').value = ''; $('#trace-date-range').hidden = true;
}
function traceGroups() { return traceScopeGroups(state, traceAgent()); }
function traceFilter() { return { project: selectedProject, query: $('#trace-search').value, ...traceDates }; }
function clearSelectedSession(message = t("此范围暂无符合条件的会话")) {
  selectedSession = null; tracePage = 1; sessionRequest++;
  const detail = clear('#session-detail'); delete detail.dataset.loading; detail.className = 'empty'; detail.append(el('p', message));
  detail.append(button(t("清除时间和搜索条件"), () => { resetTraceSearch(); renderSessions(); }, 'text-button'));
}
function renderTraceProjects() {
  const groups = traceGroups(), chosen = groups.find(group => group.id === selectedProject);
  setText($('#trace-project-label'), chosen?.name ?? t("全部项目"));
  attr($('#trace-project-label'), 'title', chosen?.root || chosen?.name || t("当前 Agent 的全部项目"));
  const options = clear('#trace-project-options'), query = $('#trace-project-search').value.trim().toLocaleLowerCase();
  const add = (id, name, root, count) => {
    const item = button('', () => {
      selectedProject = id; traceProjectMemory.set(traceAgent(), id); $('#trace-project-picker').open = false;
      clearSelectedSession(); renderSessions();
    }, 'dropdown-choice trace-project-option');
    attr(item, 'aria-pressed', String(selectedProject === id));
    const heading = el('span', '', 'trace-project-option-title'); heading.append(el('strong', name), el('small', t("{0} 个会话", count))); item.append(heading);
    if (root) item.append(el('small', root)); options.append(item);
  };
  add(undefined, t("全部项目"), '', groups.reduce((count, group) => count + group.sessions.length, 0));
  const matches = groups.filter(group => `${group.name} ${group.root}`.toLocaleLowerCase().includes(query));
  for (const group of matches) add(group.id, group.name, group.root || t("尚未关联到已登记项目"), group.sessions.length);
  if (query && !matches.length) empty(options, t("未找到匹配的项目"));
}
function renderSessions(load = true) {
  const select = $('#session-filters select[name="agent"]'), selectedAgent = select.value;
  const agents = [...new Set(traceScopeGroups(state).flatMap(group => group.sessions.map(session => session.agentType)))].sort();
  select.replaceChildren(); const all = el('option', t("全部 Agent")); all.value = ''; select.append(all);
  for (const agent of agents) { const option = el('option', agentName(agent)); option.value = agent; select.append(option); }
  setSelectValue(select, agents.includes(selectedAgent) ? selectedAgent : '');
  const groups = traceGroups();
  if (selectedProject !== undefined && !groups.some(group => group.id === selectedProject)) { selectedProject = undefined; clearSelectedSession(); }
  renderTraceProjects();
  const sessions = traceScopeSessions(groups, traceFilter()), list = clear('#session-list');
  setText($('#trace-session-count'), t("{0} 个会话", sessions.length));
  const today = new Date(), yesterday = new Date(today);
  yesterday.setDate(today.getDate() - 1);
  const todayKey = localDay(today), yesterdayKey = localDay(yesterday);
  const projectNames = new Map();
  for (const group of groups) for (const session of group.sessions) projectNames.set(session.id, group.name);
  let previousDay;
  for (const session of sessions) {
    const updated = new Date(sessionUpdatedAt(session) ?? NaN);
    const day = Number.isFinite(updated.getTime()) ? localDay(updated) : '';
    if (day !== previousDay) {
      const label = day === todayKey ? t("今天") : day === yesterdayKey ? t("昨天") : day || t("原始时间缺失");
      list.append(el('h3', label, 'trace-day'));
      previousDay = day;
    }
    const row = button('', () => openSession(session.id), `trace-session-row${selectedSession === session.id ? ' selected' : ''}`);
    attr(row, 'aria-current', String(selectedSession === session.id));
    const title = sessionTitle(session);
    attr(row, 'title', title);
    row.append(el('strong', title));
    const source = joinText([agentName(session.agentType), selectedProject === undefined ? projectNames.get(session.id) : ''].filter(Boolean));
    const meta = el('small', '', 'trace-session-meta');
    const origin = el('span', source);
    attr(origin, 'title', source);
    meta.append(origin, el('span', t("{0} 轮", Number(session.turnCount) || 0)));
    if (day) meta.append(el('time', dateText(updated, true)));
    row.append(meta);
    list.append(row);
  }
  if (!sessions.length) { empty(list, t("没有匹配的会话")); clearSelectedSession(); return; }
  if (!sessions.some(session => session.id === selectedSession)) {
    clearSelectedSession();
    if (load) void openSession(sessions[0].id);
  }
}
async function openSession(id, pageNumber = 1) {
  const project = projectSessionGroups(state).find(group => group.sessions.some(session => session.id === id));
  if (!project) { clearSelectedSession(t("该会话已不可用")); return; }
  const session = project.sessions.find(item => item.id === id);
  if (id !== selectedSession) sessionInfoOpen = true;
  if (pageName() !== 'sessions') {
    $('#session-filters select[name="agent"]').replaceChildren();
    const option = el('option', agentName(session.agentType)); option.value = session.agentType; $('#session-filters select[name="agent"]').append(option);
    selectedProject = project.id; traceProjectMemory.set(session.agentType, project.id);
    resetTraceSearch();
    selectedSession = id; showPage('sessions');
  }
  selectedSession = id; tracePage = pageNumber;
  renderSessions(false);
  if (selectedSession !== id) return;
  const request = ++sessionRequest;
  const target = clear('#session-detail'); target.className = 'empty'; target.dataset.loading = 'true'; setText(target, t("正在读取轮次…"));
  try {
    const detail = await api(`/api/sessions/${encodeURIComponent(id)}?page=${pageNumber}&size=10&unit=turn&view=compact`);
    if (request !== sessionRequest || selectedSession !== id || tracePage !== pageNumber || pageName() !== 'sessions') return;
    renderSessionDetail(detail);
  } catch (error) {
    if (request === sessionRequest && selectedSession === id && pageName() === 'sessions') {
      delete target.dataset.loading; setText(target, t("读取失败，请刷新重试")); notify(errorText(error.message), true);
    }
  }
}
function renderSessionDetail(detail) {
  const target = clear('#session-detail'); delete target.dataset.loading; target.className = 'trace-reading';
  const session = { ...detail.session };
  const local = state.sessions.find(item => item.id === session.id);
  if (local) {
    local.title = session.title;
    if (Number.isFinite(detail.total)) local.turnCount = detail.total;
    renderSessions(false);
  }
  const header = el('div', '', 'trace-reading-heading'), tools = el('div', '', 'trace-session-tools');
  header.append(el('h2', sessionTitle(session)), el('p', t("{0} · {1} · {2} 轮", agentName(session.agentType), traceDate(sessionStartedAt(session)), detail.total ?? 0), 'hint'), tools);
  const project = traceScopeGroups(state, session.agentType).find(group => group.sessions.some(item => item.id === session.id));
  const metadata = info(header, [[t("项目"), project?.name], [t("宿主会话 ID"), session.nativeSessionId], [t("目录"), session.cwd], [t("原始开始时间"), traceDate(sessionStartedAt(session))]]);
  metadata.id = 'trace-session-info';
  const toggle = el('button', t("会话信息"), 'trace-session-toggle');
  toggle.type = 'button';
  attr(toggle, 'aria-controls', metadata.id);
  function showInfo(open) {
    sessionInfoOpen = open;
    metadata.hidden = !open;
    attr(toggle, 'aria-expanded', open);
  }
  showInfo(sessionInfoOpen);
  toggle.addEventListener('click', () => showInfo(metadata.hidden));
  tools.append(toggle);
  target.append(header);
  const total = detail.total ?? 0, size = detail.size ?? 10, current = detail.page ?? tracePage, pages = Math.max(1, Math.ceil(total / size));
  const cards = [];
  for (const [index, group] of (detail.groups ?? []).entries()) {
    const number = group.roundNumber ?? ((current - 1) * size + index + 1);
    const startedAt = Object.hasOwn(group, 'startedAt') ? group.startedAt : traceChatTime(group.traces[0] ?? {});
    const card = taskTurnInline(group, number, startedAt, index === 0);
    cards.push({ group, card });
    target.append(card);
  }
  if (cards.length) {
    const filter = el('select');
    const options = [['normal', t("隐藏采集有缺口的轮次")], ['all', t("本页全部轮次")], ['userOnly', t("仅有用户消息")], ['assistantOnly', t("仅有助手消息")],
      ['incomplete', t("采集有缺口")], ['missingTime', t("缺少原始时间")], ['waiting_space', t("未绑定 Space")], ['failed', t("上传受阻")]];
    attr(filter, 'aria-label', t("筛选本页轮次"));
    for (const [key, label] of options) { const option = el('option', label); option.value = key; filter.append(option); }
    const noMatch = el('p', t("本页没有符合条件的轮次"), 'hint');
    noMatch.hidden = true;
    const applyFilter = () => {
      const key = filter.value || 'normal';
      for (const { group, card } of cards) card.hidden = !(key === 'normal' && group.captureStatus !== 'incomplete' || key === 'all' || group[key] || group.captureStatus === key ||
        group.uploadStatus === key || (key === 'failed' && group.uploadStatus === 'blocked'));
      noMatch.hidden = cards.some(({ card }) => !card.hidden);
    };
    filter.addEventListener('change', applyFilter);
    applyFilter();
    tools.append(filter);
    enhanceSelect(filter);
    target.append(noMatch);
  }
  if (!detail.groups?.length) empty(target, t("此会话暂无可展示轮次。"));
  if (pages > 1) {
    const pager = el('div', '', 'pagination'), previous = button(t("← 上一页"), () => openSession(selectedSession, current - 1)), next = button(t("下一页 →"), () => openSession(selectedSession, current + 1));
    previous.disabled = current <= 1; next.disabled = current >= pages;
    pager.append(previous, el('span', t("第 {0} / {1} 页 · {2} 轮", current, pages, total)), next); target.append(pager);
  }
}

function codexHookStatus(authorization) {
  if (authorization?.status === 'active') return { label: t("已接入"), tone: 'installed',
    message: t("MemOS Hook 已获信任并启用。请新建会话体验。") };
  if (authorization?.status !== 'pending') return { label: t("待授权"), tone: 'pending',
    message: t("配置已写入。暂时无法读取钩子列表，请启动 ChatGPT 或 Codex 后重新检查授权。") };
  const issues = authorization.issues ?? [];
  if (issues.some(issue => issue.reason === 'missing')) return { label: t("待授权"), tone: 'pending',
    message: t("部分 MemOS Hook 缺失或命令已变化。请点击「更新接入配置」，然后重新审核。") };
  const disabled = issues.length && issues.every(issue => issue.reason === 'disabled');
  const message = disabled ? t("{0} 个 MemOS Hook 待启用", issues.length)
    : issues.length ? t("{0} 个 MemOS Hook 待审核", issues.length) : t("请审核 MemOS Hook");
  return { label: t("待授权"), tone: 'pending', message, steps: [
    t("打开 ChatGPT「设置 → 钩子」中的「用户配置」（所有项目），或在 Codex 终端输入 /hooks。"),
    disabled ? t("找到以「MemOS CLI ·」开头的钩子，核对命令后启用。")
      : t("展开以「MemOS CLI ·」开头的钩子，核对命令后逐项点击「信任」并启用。"),
    t("回到这里点击「重新检查授权」。"),
  ] };
}
function agentActionMessage(agent, operation) {
  if (agent.id === 'grok-build' && operation !== 'uninstall') {
    if (agent.mcp?.route === 'conflict') return t("Grok 未加载预期的 MemOS 服务。请核对 GROK_HOME 和 grok mcp list --json，确认 memos 已启用且使用 --agent grok-build，然后更新接入并重启。请保留独立旧版 Cursor 的配置。");
    if (agent.mcp?.route === 'unverified') return t("Grok 配置已写入，尚未核实启动身份。请在相同环境运行 grok mcp list --json，确认 memos 使用 --agent grok-build。");
  }
  if (agent.id === 'codex-cli' && operation !== 'uninstall') {
    const status = codexHookStatus(agent.authorization);
    return t("{0}：{1}。{2}", agentDisplayName(agent.id, agent.name), status.label, status.message);
  }
  const status = {
    install: t("已完成 MemOS 接入配置"),
    repair: t("已更新 MemOS 接入配置"),
    uninstall: t("已移除 MemOS 接入配置"),
  }[operation];
  const name = agent.id === 'deepseek-harness' ? 'DSH' : agentDisplayName(agent.id, agent.name);
  const next = operation !== 'uninstall' && agent.id === 'prime-agent'
    ? t("重启 {0} 或执行 /reload 后生效", name) : t("重启 {0} 后生效", name);
  return t("{0}，{1}", status, next);
}
const agentUsageNotes = {
  'codex-cli': [t("ChatGPT 桌面端和 Codex 命令行共用同一份用户配置时，只需接入一次。"),
    t("也可从输入框附近的「审核钩子」（Review hooks）进入。旧版只显示「钩子 1」等编号时，请先更新接入配置。")],
  'cursor-cli': [t("需开启 transcripts；首条请求可能没有记忆概览。")],
  'copilot-cli': [t("无法自动注入时，可通过 Skill 检索记忆。")],
  'grok-build': [t("首条请求无记忆概览，可通过 Skill 检索。")],
  workbuddy: [
    t("当前接入适用于 WorkBuddy macOS 桌面版。"),
    t("原生 memos 命令依赖宿主的 Mods 运行环境。无界面会话还需启用进程执行权限并设置 CBC_ENABLE_FUNCTION_HOOKS=true。"),
  ],
  'kimi-code': [t("Kimi Code 与本地服务须在同一台电脑上运行。")],
  zcode: [t("请使用 ZCode 桌面版接入。")],
  trae: [t("仅支持国内桌面版；会话记录可能不完整。")],
  'antigravity-cli': [t("空间管理需要宿主提供可验证的当前轮身份。")],
  'antigravity-app': [t("每个侧边栏项目独立绑定 Space。项目记忆仅用于这些项目中的会话。")],
  'devin-cli': [t("会话记录可能不包含完整回复。")],
  'codebuddy-cli': [t("Windows 需安装 Git Bash。")],
  'opencode-v1': [t("需匹配宿主主版本；v1、v2 不能同时启用。")],
  'opencode-v2': [t("需匹配宿主主版本；v1、v2 不能同时启用。")],
  'cline-cli': [t("仅支持单会话 CLI，不支持多会话 Hub。")],
  pi: [t("请启用 Pi 的原生 Bash spawnHook。")],
  'prime-agent': [t("原生终端通过 Skill 按需检索记忆。")],
  'doubao-work': [t("请使用 macOS 的本机电脑模式。")],
  'qwenwork-cn': [t("接入适用于 macOS 本机模式，接入后开始采集新会话。")],
};
async function changeAdapter(agent, operation, notice, skillDirectory) {
  const generation = noticeGeneration;
  const current = () => pageName() === 'agents' && generation === noticeGeneration;
  const label = { install: t("安装"), repair: t("更新"), uninstall: t("卸载") }[operation];
  if (current()) notifyAgent(t("{0} 接入正在{1}…", agentDisplayName(agent.id, agent.name), label), false, notice);
  let result;
  try {
    result = await api(`/api/adapters/${encodeURIComponent(agent.id)}/${operation}`, skillDirectory === undefined ? {} : { skillDirectory });
  } catch (error) {
    if (current()) notifyAgent(t("{0} 接入{1}失败：{2}", agentDisplayName(agent.id, agent.name), label, errorText(error.message)), true, notice);
    return;
  }
  if (current()) notifyAgent(agentActionMessage({ ...agent, ...result }, operation), result?.mcp?.route === 'conflict');
  try { await reload(); }
  catch (error) { if (current()) notifyAgent(t("{0} 接入{1}已完成，刷新失败：{2}", agentDisplayName(agent.id, agent.name), label, errorText(error.message)), true); }
}

async function renderAgents({ backgroundAuthorization = false } = {}) {
  const request = reloadRequest, available = await api('/api/adapters?defaultsOnly=1');
  const current = () => pageName() === 'agents' && request === reloadRequest;
  if (!current()) return;
  adapters = available;
  const list = clear('#agent-list');
  let checkAuthorization;
  for (const agent of adapters) {
    const authorization = agent.id === 'codex-cli' && agent.installed;
    const showInstall = agent.detected && !agent.installed;
    const incompatible = agent.support === 'incompatible';
    const card = el('section', '', 'card'), heading = el('div', '', 'agent-title');
    const status = authorization ? badge('unverified', t("正在检查授权…"))
      : badge(agent.installed ? 'installed' : 'unverified', agent.installed ? t("已接入") : t("未接入"));
    const name = el('h2', agentDisplayName(agent.id, agent.name));
    heading.append(name, status); card.append(heading);
    const supported = agent.versionBefore ? t("早于 {0}", agent.versionBefore)
      : agent.minimumVersion ? t("{0} 及以上", agent.minimumVersion)
      : Array.isArray(agent.versions) ? joinText(agent.versions, ', ') : JSON.stringify(agent.versions ?? null);
    const compatibility = {
      'version-matched': t("版本匹配"), 'range-matched': t("符合范围"),
      'not-detected': t("未检测到宿主"), incompatible: t("不兼容"),
    };
    const version = agent.id === 'codex-cli' ? agent.version?.replace(/^codex(?:[- ]cli)?\s+/i, '') : agent.version;
    const source = { chatgpt: t("ChatGPT 内置 Codex"), desktop: t("Codex 桌面版"), cli: t("Codex 命令行") }[agent.codexHost];
    const versionUnknown = authorization && !agent.detected;
    const detection = source ?? (agent.detected ? t("已检测到") : versionUnknown ? t("未能读取版本") : t("未检测到"));
    const support = versionUnknown ? t("待核实") : compatibility[agent.support] ?? t("待核实");
    info(card, [[t("宿主检测"), detection], [t("探测版本"), version],
      [t("适配版本"), supported], [t("兼容核对"), support]]);
    if (authorization) {
      const message = el('div', '', 'hook-review');
      attr(message, 'aria-live', 'polite');
      card.append(message);
      checkAuthorization = async () => {
        const result = await api('/api/adapters/codex-cli/authorization').catch(() => ({ status: 'unknown' }));
        if (!current() || adapters !== available) return;
        agent.authorization = result;
        const next = codexHookStatus(result);
        heading.replaceChildren(name, badge(next.tone, next.label));
        message.replaceChildren(el(next.steps ? 'strong' : 'p', next.message));
        if (next.steps) {
          const steps = el('ol');
          for (const step of next.steps) steps.append(el('li', step));
          message.append(steps);
        }
        recheck.className = next.steps ? '' : 'secondary';
        return agent;
      };
    }
    if (agent.id === 'cursor-cli' && incompatible) card.append(el('p', t("此版本请通过 Grok Build 接入。"), 'muted'));
    if (agent.id === 'kimi-code' && incompatible && agent.minimumVersion) card.append(el('p', t("请将 Kimi Code 升级到 {0} 或更高版本。", agent.minimumVersion), 'muted'));
    if (agent.id === 'workbuddy' && incompatible && agent.minimumVersion) card.append(el('p', t("请确认 WorkBuddy 桌面版已升级到 {0} 或更高版本。", agent.minimumVersion), 'muted'));
    const usageNotes = agentUsageNotes[agent.id] ?? [];
    if (usageNotes.length) {
      const notes = el('details', '', 'detail'), items = el('ul', '', 'agent-notes');
      for (const text of usageNotes) items.append(el('li', text));
      notes.append(el('summary', t("使用提示")), items); card.append(notes);
    }
    let skillDirectory;
    if (agent.id === 'qwenwork-cn' && showInstall) {
      const advanced = el('details', '', 'detail');
      const field = el('div', '', 'agent-skill-field'), label = el('label');
      skillDirectory = el('input'); skillDirectory.type = 'text'; skillDirectory.name = 'skillDirectory';
      const hint = el('p', t("默认自动识别。仅在无法识别隔离账号时填写，后续更新沿用安装目录。"), 'hint');
      hint.id = 'qwenwork-skill-directory-hint';
      attr(skillDirectory, 'placeholder', t("输入绝对路径"));
      attr(skillDirectory, 'aria-describedby', hint.id);
      label.append(el('span', t("千问办公个人 Skill 目录")), skillDirectory);
      field.append(label, hint);
      advanced.append(el('summary', t("手动指定 Skill 目录（可选）")), field);
      card.append(advanced);
    }
    const controls = el('div', '', 'actions'), notice = el('div', '', 'notice');
    notice.hidden = true; attr(notice, 'role', 'status'); attr(notice, 'aria-live', 'polite');
    const recheck = authorization && button(t("重新检查授权"), async () => {
      const generation = noticeGeneration;
      const latest = await renderAgents();
      if (latest && pageName() === 'agents' && generation === noticeGeneration) notifyAgent(agentActionMessage(latest, 'repair'));
    });
    if (recheck) controls.append(recheck);
    const actions = agent.installed ? [[t("更新接入配置"), 'repair'], [t("停止接入"), 'uninstall']]
      : showInstall ? [[t("接入 MemOS"), 'install']] : [];
    for (const [label, operation] of actions) {
      const blocked = operation !== 'uninstall' && (incompatible || ((agent.versionBefore || agent.minimumVersion) && !agent.detected));
      if (blocked) {
        const control = el('button', label, 'unavailable');
        control.type = 'button';
        control.disabled = true;
        controls.append(control);
      } else {
        controls.append(button(label, () => changeAdapter(agent, operation, notice, skillDirectory?.value?.trim() || undefined), operation === 'install' ? '' : 'secondary'));
      }
    }
    if (controls.children.length) card.append(controls, notice);
    list.append(card);
  }
  if (!adapters.length) empty(list, t("未加载 Agent 配置"));
  const pending = checkAuthorization?.();
  if (!backgroundAuthorization) return pending;
}
let clearSavedKey = false, revealedSavedKey = null, keyVisibilityRequest = 0;
function updateApiKeyVisibility(visible = false) {
  const key = $('#config-form').elements.apiKey, toggle = $('#toggle-api-key');
  key.type = visible ? 'text' : 'password';
  setText(toggle, t(visible ? "隐藏" : "显示"));
  attr(toggle, 'aria-label', t(visible ? "隐藏 API Key" : "显示 API Key"));
  attr(toggle, 'aria-pressed', String(visible));
  toggle.disabled = !key.value && (!config.keyConfigured || clearSavedKey);
}
function renderSettings() {
  const form = $('#config-form');
  form.elements.baseUrl.value = config.baseUrl ?? '';
  form.elements.userId.defaultValue = config.userId;
  form.elements.userId.value = config.userId;
  setSelectValue(form.elements.historyLookbackUnit, config.historyLookback.unit);
  form.elements.historyLookbackCount.value = config.historyLookback.count;
  form.elements.historyLookbackCount.max = config.historyLimits[config.historyLookback.unit];
  form.elements.historyTurnLimit.value = config.historyTurnLimit;
  form.elements.historyTurnLimit.max = config.historyLimits.turns;
  clearSavedKey = false;
  keyVisibilityRequest++; revealedSavedKey = null;
  form.elements.apiKey.value = '';
  form.elements.apiKey.placeholder = config.keyConfigured ? '*****' : '';
  updateApiKeyVisibility();
  $('#clear-api-key').disabled = !config.keyConfigured;
}
function confirmUserIdChange({ currentUserId, userId }) {
  const dialog = $('#user-id-dialog');
  const settings = $('#settings-dialog');
  setText($('#user-id-current'), currentUserId);
  setText($('#user-id-next'), userId);
  dialog.returnValue = '';
  dialog.showModal();
  confirmingUserId = true;
  settings.setAttribute('closedby', 'none');
  return new Promise(resolve => {
    dialog.addEventListener('close', () => {
      confirmingUserId = false;
      settings.removeAttribute('closedby');
      resolve(dialog.returnValue === 'confirm');
    }, { once: true });
  });
}
function openSettings(trigger = $('#open-settings')) {
  return action(trigger, async () => {
    if (!config.historyLimits) config = await api('/api/config');
    if (!config.historyLimits) throw new Error('后台服务版本已过期，请重新打开 Viewer 更新服务。');
    settingsTrigger = trigger;
    renderSettings(); setText($('#config-notice'), '');
    if (!$('#settings-dialog').open) {
      $('#settings-dialog').showModal();
      $('#settings-title').focus();
    }
  });
}

window.addEventListener('hashchange', () => {
  clearNotices(); const report = pageNotifier();
  window.scrollTo({ top: 0 }); return reload().catch(error => report(errorText(error.message), true));
});
window.addEventListener('resize', updateExperienceValidationToggles);
document.querySelectorAll('[data-page]').forEach((node) => node.addEventListener('click', () => showPage(node.dataset.page)));
for (const prefix of ['#memory-', '#all-memory-']) {
  $(prefix + 'agent').addEventListener('change', () => {
    memoryFilters.agent = $(prefix + 'agent').value;
    if (memoryFilters.agent && !memoryFilters.options.projects.some(project =>
        project.id === memoryFilters.project && project.agent_types.includes(memoryFilters.agent))) memoryFilters.project = '';
    renderMemoryFilters();
    return memory.all ? startTopics() : renderMemorySpaces();
  });
  $(prefix + 'project').addEventListener('change', () => {
    memoryFilters.project = $(prefix + 'project').value;
    renderMemoryFilters();
    return memory.all ? startTopics() : renderMemorySpaces();
  });
}
$('#memory-all-spaces').addEventListener('click', openAllTopics);
$('#memory-time').addEventListener('change', () => {
  const value = $('#memory-time').value;
  $('#memory-date-range').hidden = value !== 'custom';
  setText($('#memory-date-error'), '');
  if (value === 'custom') {
    const dates = memoryQuery(), today = shanghaiDay.format(Date.now());
    $('#memory-from').max = today; $('#memory-to').max = today;
    $('#memory-from').value = dates.from ?? ''; $('#memory-to').value = dates.to ?? '';
    return;
  }
  memoryFilters.time = value;
  return startTopics();
});
function applyMemoryDates() {
  const from = $('#memory-from').value, to = $('#memory-to').value;
  if (!from || !to || from > to || to > shanghaiDay.format(Date.now())) {
    setText($('#memory-date-error'), t("请选择有效的起止日期")); return;
  }
  setText($('#memory-date-error'), '');
  Object.assign(memoryFilters, {time: 'custom', from, to});
  return startTopics();
}
$('#memory-date-apply').addEventListener('click', applyMemoryDates);
$('#all-memory-filters').addEventListener('submit', event => {
  event.preventDefault(); if ($('#memory-time').value === 'custom') return applyMemoryDates();
});
$('#memory-date-cancel').addEventListener('click', () => {
  setSelectValue($('#memory-time'), memoryFilters.time);
  $('#memory-date-range').hidden = memoryFilters.time !== 'custom';
  $('#memory-from').value = memoryFilters.from; $('#memory-to').value = memoryFilters.to;
  setText($('#memory-date-error'), '');
});
$('#memory-back').addEventListener('click', backToMemorySpaces);
const memoryTopicSearch = $('#memory-topic-search');
function updateMemoryTopicSearch(event) {
  if (event.isComposing) return;
  const query = event.currentTarget.value.trim().toLowerCase();
  if (query === memoryFilters.query) return;
  memoryFilters.query = query;
  memory.topics = null;
  return loadMemoryTopics(1);
}
memoryTopicSearch.addEventListener('input', updateMemoryTopicSearch);
memoryTopicSearch.addEventListener('compositionend', updateMemoryTopicSearch);
const memoryDialog = $('#memory-dialog');
let memoryBackdropPress = false;
function onMemoryBackdrop(event) {
  if (event.target !== memoryDialog) return false;
  const { left, right, top, bottom } = memoryDialog.getBoundingClientRect();
  return event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom;
}
memoryDialog.addEventListener('pointerdown', event => {
  memoryBackdropPress = event.isPrimary && event.button === 0 && onMemoryBackdrop(event);
});
memoryDialog.addEventListener('pointercancel', () => { memoryBackdropPress = false; });
memoryDialog.addEventListener('click', event => {
  const dismiss = memoryBackdropPress && event.detail > 0 && onMemoryBackdrop(event);
  memoryBackdropPress = false;
  if (dismiss) memoryDialog.close();
});
$('#close-memory').addEventListener('click', () => memoryDialog.close());
memoryDialog.addEventListener('close', () => {
  if (memoryDialog.open) return;
  memoryBackdropPress = false;
  memoryDetailRequest++;
  memory.topic = null; memory.entries = null; memory.pages = {};
  clear('#memory-entries');
  if (pageName() === 'memories' && memoryTrigger?.isConnected) memoryTrigger.focus();
  memoryTrigger = null;
});
$('#refresh-memory-entries').addEventListener('click', event => action(event.currentTarget, async () => {
  const topic = memory.topic;
  try {
    const { changed, list } = await refreshSpaceAccess(topicList?.controller.signal);
    if (changed && pageName() === 'memories') {
      if (memory.all) await startTopics();
      else await loadMemorySpaces(list);
      notify(t("Space 访问权限或云连接已变更，已更新本地绑定。"));
    }
    if (topic && topic === memory.topic) await loadMemoryEntries();
  } catch (error) {
    if (topic !== memory.topic) return;
    setText($('#memory-detail-notice'), errorText(error.message)); $('#memory-detail-notice').hidden = false;
  }
}));
$('#refresh').addEventListener('click', (event) => {
  if (event.currentTarget.disabled) return;
  return action(event.currentTarget, async () => {
    if (pageName() === 'memories') {
      setText($('#refresh-label'), t("刷新中…"));
      try {
        if (memory.all) return await startTopics(true);
        const { changed, list } = await refreshSpaceAccess();
        if (pageName() !== 'memories' || memory.all) return;
        await loadMemorySpaces(list);
        if (changed) notify(t("Space 访问权限或云连接已变更，已更新本地绑定。"));
      }
      finally { setText($('#refresh-label'), t("刷新")); }
      return;
    }
    const changed = pageName() === 'projects' && config.connectionConfigured && (await refreshSpaceAccess()).changed;
    if (pageName() === 'projects') await loadProjectOptions(true);
    await reload();
    if (changed) notify(t("Space 访问权限或云连接已变更，已更新本地绑定。"));
    if (pageName() === 'sessions' && selectedSession) await openSession(selectedSession, tracePage);
  });
});
$('#all-sessions').addEventListener('click', () => {
  setSelectValue($('#session-filters select[name="agent"]'), '');
  selectedProject = undefined;
  resetTraceSearch();
  clearSelectedSession();
  showPage('sessions');
});
$('#binding-agent').addEventListener('change', () => renderBindings(1));
const bindingSearch = $('#binding-directory-name');
function updateBindingSearch(event) {
  if (event.isComposing) return;
  const query = event.currentTarget.value.trim().toLowerCase();
  if (query === bindingQuery) return;
  bindingQuery = query;
  renderBindings(1);
}
bindingSearch.addEventListener('input', updateBindingSearch);
bindingSearch.addEventListener('compositionend', updateBindingSearch);
$('#project-form select[name="agentType"]').addEventListener('change', () => { const report = pageNotifier(); void loadProjectOptions().catch(error => report(errorText(error.message), true)); });
$('#project-form select[name="root"]').addEventListener('change', () => {
  const form = $('#project-form');
  if (recoveredSpace) setSelectValue(form.elements.spaceId, '');
  recoveredSpace = undefined;
  form.elements.spaceName.value = '';
  if (projectSpaceMode === 'bind') renderBindingSpaces();
  else updateProjectSelection();
});
for (const [id, mode] of [['#space-mode-bind', 'bind'], ['#space-mode-create', 'create']]) {
  $(id).addEventListener('click', () => setProjectSpaceMode(mode));
  $(id).addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key) || projectSaving) return;
    event.preventDefault();
    const next = event.key === 'Home' ? 'bind' : event.key === 'End' ? 'create' : mode === 'create' ? 'bind' : 'create';
    setProjectSpaceMode(next); $(next === 'create' ? '#space-mode-create' : '#space-mode-bind').focus();
  });
}
$('#project-form').addEventListener('input', updateProjectSelection);
$('#project-form').addEventListener('submit', async (event) => {
  event.preventDefault(); const form = event.currentTarget;
  const dialog = $('#space-create-dialog');
  if (projectSaving || dialog.open) return;
  const project = projectOptions.find(project => projectOptionKey(project) === form.elements.root.value);
  if (!project || !form.elements.agentType.value || projectSpaceBlocked(project)) return;
  const create = projectSpaceMode === 'create', value = (create ? form.elements.spaceName.value : form.elements.spaceId.value).trim();
  if (!create && !bindingSpaceChoices().some(space => space.space_id === value)) return;
  const input = { name: project.name, root: project.root, agentType: form.elements.agentType.value, ...(project.hostProjectId ? { hostProjectId: project.hostProjectId } : {}), ...(project.workspaceKey ? { workspaceKey: project.workspaceKey } : {}), ...(create ? { spaceName: value } : { spaceId: value }) };
  if (projectSpaceLimitReached(input)) return;
  if (!create) return saveProjectBinding(input);
  pendingProjectBinding = input;
  setText($('#space-confirm-name'), value || (project.hostProjectId ? project.name : '') || project.root.replace(/[\\/]+$/, '').split(/[\\/]/).at(-1) || project.root);
  setText($('#space-confirm-agent'), agentName(input.agentType));
  setText($('#space-confirm-project'), `${project.name} · ${project.root}`);
  dialog.showModal(); $('#space-create-cancel').focus();
});
$('#space-create-confirm').addEventListener('click', () => { if (pendingProjectBinding) return saveProjectBinding(pendingProjectBinding); });
$('#space-create-cancel').addEventListener('click', () => $('#space-create-dialog').close());
$('#space-create-dialog').addEventListener('cancel', event => { if (projectSaving) event.preventDefault(); });
$('#space-create-dialog').addEventListener('close', () => {
  if (!projectSaving) { pendingProjectBinding = undefined; $('#project-form').querySelector('button[type="submit"]').focus(); }
});
$('#session-filters').addEventListener('submit', event => { event.preventDefault(); });
$('#session-filters select[name="agent"]').addEventListener('change', () => {
  selectedProject = traceProjectMemory.get(traceAgent()); $('#trace-project-search').value = ''; $('#trace-project-picker').open = false;
  clearSelectedSession(); renderSessions();
});
$('#trace-project-search').addEventListener('input', renderTraceProjects);
$('#trace-search').addEventListener('input', () => { renderSessions(); });
function localDay(date) { return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`; }
$('#trace-time').addEventListener('change', () => {
  const value = $('#trace-time').value;
  $('#trace-date-range').hidden = value !== 'custom';
  if (value === 'custom') {
    const form = $('#session-filters');
    form.elements.from.max = form.elements.to.max = localDay(new Date());
    form.elements.from.value = traceDates.from; form.elements.to.value = traceDates.to; return;
  }
  traceTime = value; const today = new Date(), start = new Date(today); if (value === 'week') start.setDate(start.getDate() - 6);
  traceDates = value === 'all' ? { from: '', to: '' } : { from: localDay(start), to: localDay(today) }; clearSelectedSession(); renderSessions();
});
$('#trace-date-apply').addEventListener('click', () => {
  const form = $('#session-filters'), from = form.elements.from.value, to = form.elements.to.value, today = localDay(new Date());
  if (!from || !to || from > to || from > today || to > today) { setText($('#trace-date-error'), t("请选择有效的起止日期")); return; }
  setText($('#trace-date-error'), ''); traceTime = 'custom'; traceDates = { from, to }; $('#trace-date-range').hidden = true;
  clearSelectedSession(); renderSessions();
});
$('#trace-date-cancel').addEventListener('click', () => { setSelectValue($('#trace-time'), traceTime); $('#trace-date-range').hidden = true; setText($('#trace-date-error'), ''); });
document.addEventListener('click', event => { if (!$('#trace-project-picker').contains(event.target)) $('#trace-project-picker').open = false; });
document.addEventListener('keydown', event => { if (event.key === 'Escape') { $('#trace-project-picker').open = false; $('#trace-date-cancel').click(); } });
$('#config-form').addEventListener('submit', (event) => {
  event.preventDefault(); const form = event.currentTarget;
  return action(form.querySelector('button[type="submit"]'), async () => {
    try {
      const body = {
        historyLookback: { count: Number(form.elements.historyLookbackCount.value), unit: form.elements.historyLookbackUnit.value },
        historyTurnLimit: Number(form.elements.historyTurnLimit.value),
      };
      const baseUrl = form.elements.baseUrl.value.trim();
      if (form.elements.userId.value !== form.elements.userId.defaultValue) body.userId = form.elements.userId.value;
      if (baseUrl !== (config.baseUrl ?? '')) body.baseUrl = baseUrl;
      if (form.elements.apiKey.value && form.elements.apiKey.value !== revealedSavedKey || clearSavedKey) {
        body.apiKey = form.elements.apiKey.value;
        body.authMode = 'token';
      }
      try {
        config = await api('/api/config', body, 'PUT');
      } catch (error) {
        if (!error.userIdChange) throw error;
        if (!await confirmUserIdChange(error.userIdChange)) {
          form.elements.userId.focus();
          return;
        }
        config = await api('/api/config', { ...body, confirmUserIdChange: error.userIdChange.confirmationToken }, 'PUT');
      }
      if (Object.hasOwn(body, 'apiKey') || Object.hasOwn(body, 'baseUrl')) {
        clearSpaceViews();
      }
      renderSettings(); await reload(); setText($('#config-notice'), t("设置已保存。"));
    } catch (error) { setText($('#config-notice'), t("保存失败：{0}", errorText(error.message))); throw error; }
  });
});
$('#toggle-api-key').addEventListener('click', async () => {
  const key = $('#config-form').elements.apiKey, toggle = $('#toggle-api-key');
  if (key.type === 'text') {
    keyVisibilityRequest++;
    if (revealedSavedKey !== null && key.value === revealedSavedKey) key.value = '';
    revealedSavedKey = null; updateApiKeyVisibility(); return;
  }
  if (key.value) { updateApiKeyVisibility(true); return; }
  if (!config.keyConfigured || clearSavedKey) return;
  const request = ++keyVisibilityRequest;
  toggle.disabled = true;
  try {
    const result = await api('/api/config/reveal-key', {});
    if (request !== keyVisibilityRequest) return;
    if (typeof result.apiKey !== 'string') throw new Error(t("无法读取已保存的 API Key"));
    revealedSavedKey = result.apiKey; key.value = result.apiKey;
    updateApiKeyVisibility(true);
  } catch (error) {
    if (request === keyVisibilityRequest) setText($('#config-notice'), errorText(error.message));
  } finally {
    if (request === keyVisibilityRequest) updateApiKeyVisibility(key.type === 'text');
  }
});
$('#clear-api-key').addEventListener('click', () => {
  const key = $('#config-form').elements.apiKey;
  keyVisibilityRequest++; revealedSavedKey = null;
  key.value = ''; key.placeholder = ''; clearSavedKey = true;
  updateApiKeyVisibility();
  $('#clear-api-key').disabled = true;
  key.focus();
});
$('#config-form').addEventListener('change', event => {
  if (event.target.name === 'historyLookbackUnit')
    $('#config-form').elements.historyLookbackCount.max = config.historyLimits[event.target.value];
});
$('#config-form').addEventListener('input', event => {
  if (event.target.name === 'apiKey') {
    keyVisibilityRequest++; revealedSavedKey = null;
    $('#clear-api-key').disabled = !event.target.value && !event.target.placeholder;
    updateApiKeyVisibility(event.target.type === 'text');
  }
});
$('#open-settings').addEventListener('click', event => openSettings(event.currentTarget));
$('#close-settings').addEventListener('click', () => $('#settings-dialog').close());
$('#settings-dialog').addEventListener('cancel', event => {
  if (confirmingUserId) event.preventDefault();
});
$('#settings-dialog').addEventListener('close', () => {
  $('#settings-api-key-help').hidePopover?.();
  keyVisibilityRequest++; revealedSavedKey = null;
  $('#config-form').elements.apiKey.value = ''; updateApiKeyVisibility();
  settingsTrigger?.focus();
});

reload().catch(connectionError);
document.querySelectorAll('select').forEach(enhanceSelect);
setTimeout(monitorConnection, 10000);
