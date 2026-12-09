import { el, statusLabel, sessionTitle, projectBindingTable, spaceBindingItem, projectSessionGroups, sessionStartedAt, sessionUpdatedAt, traceChatTime, taskTurnInline, traceScopeGroups, traceScopeSessions, cloudOperations, cloudDiagnosticDetail, t, setText, attr, joinText, dateText, errorText, initTranslations } from './view.js';

const $ = (selector) => document.querySelector(selector);
initTranslations();
let state = { bindings: [], projects: [], tasks: [], sessions: [], batches: [], recalls: [], diagnostics: [] };
let config = {}, adapters = [], selectedSession = null, tracePage = 1;
let reloadRequest = 0;
let memories, memoryPage = 1, selectedMemory, memoryTrigger;
let projectOptions = [], projectLoad = 0, projectPoll;
const projectCache = new Map(), projectSelections = new Map(), projectRequests = new Map();
let projectAgent = '';
let projectSpaceMode = 'create', projectSaving = false, pendingProjectBinding;
let customProjectDomain = '', projectDomainSelection = '';
let selectedProject, sessionRequest = 0;
const traceProjectMemory = new Map();
let traceTime = 'all', traceDates = { from: '', to: '' };
let serviceError = '';
let overviewTab = 'summary', diagnosticPage = 1, diagnosticListRequest = 0, diagnosticRequest = 0;
let selectedDiagnostic, diagnosticTrigger, settingsTrigger;
const pageInfo = {
  overview: t("运行概览"),
  projects: t("项目与空间"),
  memories: t("记忆列表"),
  sessions: t("会话轨迹"),
  agents: t("Agent 接入"),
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
async function api(path, body, method = 'POST') {
  const response = await fetch(path, body === undefined ? {} : { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.error?.message ?? result.error ?? result.message ?? `请求失败：${response.status}`);
    if (typeof result.spaceId === 'string') error.spaceId = result.spaceId;
    throw error;
  }
  return result;
}
async function action(button, callback) {
  const report = pageNotifier();
  button.disabled = true;
  try { await callback(); } catch (error) { report(errorText(error.message), true); } finally { button.disabled = false; }
}
function clear(selector) { const target = $(selector); setText(target, ''); target.replaceChildren(); return target; }
function empty(target, message) { target.append(el('div', message, 'empty')); }
function badge(status, override) {
  const tone = ['failed', 'blocked', 'processing-failed', 'UNAVAILABLE', 'unavailable'].includes(status) ? ' error' : ['pending', 'deferred', 'expired', 'waiting_space', 'uncertain', 'unverified', 'paused'].includes(status) ? ' warning' : '';
  return el('span', override ?? statusLabel(status), `badge${tone}`);
}
function button(text, callback, className = 'secondary') {
  const node = el('button', text, className); node.type = 'button'; node.addEventListener('click', () => action(node, callback)); return node;
}
function info(target, rows) {
  const list = el('dl', '', 'metadata');
  for (const [title, value] of rows) list.append(el('dt', title), el('dd', value == null || value === '' ? '—' : value));
  target.append(list);
}
function formatDate(value) { return dateText(value); }
function pageName() {
  const name = window.location.hash.slice(1);
  return Object.hasOwn(pageInfo, name) ? name : 'overview';
}
function showPage(name) {
  if (serviceError) { notify(serviceError, true); return; }
  if (!Object.hasOwn(pageInfo, name)) name = 'overview';
  if (window.location.hash !== `#${name}`) window.location.hash = `#${name}`;
  else { const report = pageNotifier(); return reload().catch(error => report(errorText(error.message), true)); }
}
function renderPage() {
  if (pageName() === 'overview') return renderOverview();
  if (pageName() === 'projects') return renderProjects();
  if (pageName() === 'memories') return renderMemories();
  if (pageName() === 'sessions') {
    if (selectedSession && $('#session-detail').dataset.loading === 'true') void openSession(selectedSession, tracePage);
    else renderSessions();
  }
  if (pageName() === 'agents') return renderAgents();
}
async function reload() {
  const name = pageName(), request = ++reloadRequest;
  if (noticePage !== name) clearNotices();
  if (name !== 'sessions') sessionRequest++;
  if (name !== 'memories' && $('#memory-dialog').open) $('#memory-dialog').close();
  if (projectPoll) { clearTimeout(projectPoll); projectPoll = undefined; }
  document.querySelectorAll('.page').forEach(node => { node.hidden = node.id !== name; });
  document.querySelectorAll('.nav').forEach(node => { node.classList.toggle('active', node.dataset.page === name); attr(node, 'aria-current', node.dataset.page === name ? 'page' : 'false'); });
  setText($('#page-title'), pageInfo[name]);
  diagnosticListRequest++;
  if (name === 'memories') {
    const next = memories ?? await loadMemories();
    if (request !== reloadRequest || name !== pageName()) return;
    memories = next;
    setText($('#updated-at'), t("示例数据 · 未连接云端"));
    return renderPage();
  }
  try {
    const health = await api('/api/health');
    if (request !== reloadRequest || name !== pageName()) return;
    if (health.apiVersion !== 12) {
      serviceError = '后台服务版本已过期，请重新打开 Viewer 更新服务。';
      throw new Error(serviceError);
    }
    const [nextState, nextConfig, nextAdapters] = await Promise.all([
      name === 'projects' ? api('/api/bind').then(bindings => ({ ...state, bindings })) : api('/api/state'),
      api('/api/config'), api('/api/adapters/installed'),
    ]);
    if (request !== reloadRequest || name !== pageName()) return;
    serviceError = '';
    state = nextState; config = nextConfig; adapters = Array.isArray(nextAdapters) ? nextAdapters : nextAdapters.agents ?? nextAdapters.adapters ?? [];
    setText($('#connection'), config.connectionConfigured ? t("连接已配置") : t("待配置云连接")); $('#connection').className = config.connectionConfigured ? 'badge' : 'badge warning';
    await renderPage();
    if (request === reloadRequest && window.location.hash === '#settings') openSettings();
    if (request === reloadRequest && name === pageName()) setText($('#updated-at'), t("更新于 {0}", dateText(new Date(), true)));
  } catch (error) {
    if (request === reloadRequest && name === pageName()) throw error;
  }
}
// Temporary display fixtures only; never enter the plugin's persistent memory store.
async function loadMemories() {
  const projects=[
  {id:'8f2c6a10-4e7b-49d3-9a65-2c1b7e903d84',name:'MemOS 项目记忆插件'},
  {id:'b73e9d25-6a40-4f18-8c02-d5e7a1963b40',name:'工程协作规范'},
  {id:'c41a8f63-2d95-47e0-b618-9a3f5d72e046',name:'Viewer 工作台'}
  ];
  return [
  [0,'项目空间的绑定范围','项目空间的绑定单位为 Agent 与项目目录。同一目录下的不同 Agent 独立维护各自的关联，查询和解绑均根据当前会话提供的身份定位项目。\n\n当会话位于项目子目录时，沿用现有的目录匹配规则。不能根据工具的临时工作目录或最近使用过的会话推测目标项目。'],
  [0,'对话解绑：唯一空间直解绑，多空间按选择执行','用户明确要求解绑当前项目，但没有提供 Space ID 时，先查询当前项目的本地绑定。没有绑定时告知无需操作；只有一个绑定时直接解绑；存在多个绑定时展示列表，等待用户选择。\n\n用户可以回复编号、多个 ID 或“全部”。跨轮选择保留原列表中的 ID 映射，并使用当前轮入口重新核对项目范围。后续新增的空间不会自动加入此前的选择。\n\n多个目标复用现有单 ID 解绑接口，按顺序独立执行。已解绑和已无关联分别报告；遇到身份失效或结果未确认时，停止剩余操作并核对实际状态。'],
  [1,'功能开发优先复用现有实现','新增功能前先阅读现有调用链，确认已有函数是否能满足需求。可以复用的查询、身份解析和事务逻辑应直接沿用。\n\n只有在已有实现无法表达新行为时才增加必要代码。避免重复复制工具，或引入没有实际用途的变量、常量和配置项。'],
  [0,'跨轮选择保持原始 ID 映射','用户在下一轮回复编号时，编号对应的是之前展示的列表，而不是重新查询后的排序。\n\n执行前使用当前轮入口检查 Agent、项目和目标绑定。范围发生变化时重新展示列表；已消失的目标报告已无关联，不声称由本次请求删除。'],
  [2,'记忆列表采用项目与话题的只读视图','记忆列表展示项目名称、项目 ID 和 Topic，支持按项目筛选，以及搜索项目名称、项目 ID 或话题。\n\n点击话题后展示完整记忆内容、创建时间和记忆 ID。详情保持只读，不提供编辑、删除或轨迹关联入口。'],
  [1,'交付前执行测试与构建检查','开发完成后先运行相关测试，再执行项目已有的 lint、类型检查、完整测试和构建。\n\n汇报应说明修改文件、实际验证结果与剩余风险。自动测试未覆盖的真实宿主交互，需要单独列为验收边界。'],
  [0,'解绑保留云端空间和已有记忆','解绑只移除当前 Agent 与项目的本地关联，并取消该目标尚未完成的投递。云端 Space、已有轨迹和发送回执继续保留。\n\n最后一个空间解绑后停止该范围的采集和记忆操作。重新绑定从新的采集边界恢复，不自动恢复已取消的队列。'],
  [2,'相同项目下的 Agent 独立关联','相同项目目录可以分别被多个 Agent 使用。各 Agent 的绑定集合独立，操作其中一个 Agent 不应改变其他 Agent 的空间关联。\n\n界面展示和后台查询应遵循同一项目定位规则，避免将不同范围的数据合并为一次操作。'],
  [1,'先阅读调用链再设计修改','实现前梳理入口、服务和存储层的调用关系，明确现有行为与新需求的差异。\n\n修改围绕具体差异展开，保留已验证的能力，避免为了单次需求扩展不必要的抽象层。'],
  [0,'批量解绑准确报告部分完成','多个解绑请求是独立操作，不构成一个整批事务。前面的目标成功后，后续请求仍可能因为身份失效或本地服务异常而停止。\n\n结果汇总分别列出已解绑、已无关联、失败或未确认、未执行目标。响应丢失后查询不到绑定，仅能说明当前已无关联，不能证明本次调用成功。'],
  [2,'项目身份在列表和详情中保持一致','列表同时展示项目名称和完整项目 ID，便于区分同名项目。进入记忆详情后，顶部继续保留同一项目上下文。\n\n话题标题用于快速浏览，详细记忆内容在独立阅读区域中展示，避免把全部正文堆在列表内。'],
  [1,'先以独立 HTML 草图确认交互','界面设计阶段使用独立 HTML 和示例数据，先确认信息层级、列表字段和详情布局。\n\n草图不连接真实数据，也不触发任何业务写入。用户确认设计后，再单独实施正式 Viewer 功能。'],
  [0,'保留工作区已有改动','实施需求前检查工作区状态，识别已有修改。在当前实现上追加任务所需差异，不回退其他工作。\n\n完成后核对改动范围，只提交与已授权需求有关的文件和行为。'],
  [2,'长话题在详情中完整阅读','列表中的 Topic 使用单行省略，保持每一行的扫描效率。点击后在详情中展示完整标题和记忆正文。\n\n正文采用正常段落与留白，项目和记忆标识允许换行，避免长 ID 挤压阅读区域。']
  ].map(([project,topic,content],index)=>({projectId:projects[project].id,projectName:projects[project].name,topic,content,createdAt:'2026-11-30T'+String(10+Math.floor(index/6)).padStart(2,'0')+':'+String((index*7)%60).padStart(2,'0')+':00+08:00',memoryId:projects[project].id+'::memory_'+String(index+1).padStart(6,'0')}));
}
function renderMemories() {
  const project = $('#memory-project').value, select = clear('#memory-project');
  const all = el('option', t("全部项目")); all.value = ''; select.append(all);
  for (const [id, name] of new Map(memories.map(record => [record.projectId, record.projectName]))) {
    const option = el('option', name); option.value = id; select.append(option);
  }
  select.value = memories.some(record => record.projectId === project) ? project : '';
  const query = $('#memory-search').value.trim().toLocaleLowerCase();
  const items = memories.filter(record => (!select.value || record.projectId === select.value)
    && (!query || [record.projectName, record.projectId, record.topic].some(value => value.toLocaleLowerCase().includes(query))));
  const pages = Math.max(1, Math.ceil(items.length / 8)); memoryPage = Math.min(memoryPage, pages);
  const list = clear('#memory-list');
  for (const record of items.slice((memoryPage - 1) * 8, memoryPage * 8)) {
    const row = el('tr'), projectId = el('td'), topic = el('td');
    projectId.append(el('span', record.projectId, 'mono memory-project-id'));
    const open = button(record.topic, () => openMemoryDetail(record.memoryId), 'text-button memory-topic');
    open.dataset.memoryId = record.memoryId;
    attr(open, 'title', record.topic); attr(open, 'aria-label', t("查看记忆详情：{0}", record.topic));
    topic.append(open); row.append(el('td', record.projectName, 'memory-project-name'), projectId, topic); list.append(row);
  }
  if (!items.length) { const row = el('tr'), cell = el('td', t("没有匹配的记忆，请调整搜索条件或项目筛选。"), 'empty'); attr(cell, 'colspan', '3'); row.append(cell); list.append(row); }
  setText($('#memory-total'), t("共 {0} 条 Topic", items.length));
  const pagination = clear('#memory-pagination');
  if (pages > 1) {
    const bar = el('div', '', 'pagination');
    const prev = button(t("← 上一页"), () => { memoryPage--; renderMemories(); });
    const next = button(t("下一页 →"), () => { memoryPage++; renderMemories(); });
    prev.disabled = memoryPage <= 1; next.disabled = memoryPage >= pages;
    bar.append(prev, el('span', t("第 {0} / {1} 页", memoryPage, pages)), next); pagination.append(bar);
  }
  if (selectedMemory) openMemoryDetail(selectedMemory);
}
function openMemoryDetail(id) {
  const record = memories.find(item => item.memoryId === id), dialog = $('#memory-dialog');
  if (!record) { dialog.close(); notify(t("该记忆已不在当前列表中。")); return; }
  if (!dialog.open) memoryTrigger = document.activeElement;
  selectedMemory = id;
  const target = clear('#memory-detail'), project = el('div', '', 'memory-project-context');
  info(project, [[t("项目名称"), record.projectName], [t("项目 ID"), record.projectId]]);
  target.append(project, el('p', t("Topic · 记忆主题"), 'memory-topic-label'), el('h3', record.topic, 'memory-detail-topic'),
    el('h3', t("记忆内容")), el('div', record.content, 'memory-content'), el('h3', t("记忆信息")));
  info(target, [[t("创建时间"), formatDate(record.createdAt)], [t("记忆 ID"), record.memoryId]]);
  target.append(el('p', t("示例记忆 · 仅用于界面预览"), 'hint'));
  if (!dialog.open) { dialog.showModal(); $('#close-memory').focus(); }
}

function renderOverview() {
  const metrics = clear('#metrics');
  const sessions = projectSessionGroups(state).flatMap(group => group.sessions);
  const pending = state.batches.filter(batch => !batch.uploaded && batch.status === 'pending');
  const retrying = pending.filter(batch => batch.attempts > 0);
  const expired = state.batches.filter(batch => batch.status === 'expired');
  const failed = state.batches.filter(batch => ['failed', 'blocked', 'processing-failed', 'expired'].includes(batch.status) || batch.processingStatus === 'failed');
  for (const [title, value, helpId, helpText] of [
    [t("已启用绑定"), (state.bindings ?? []).filter(scope => scope.active === true).length],
    [t("采集会话"), sessions.length],
    [t("待上传批次"), pending.length, 'pending-batches-help', t("会话消息按批上传。这里是正在排队的批次数，通常无需操作。")],
    [t("需关注批次"), failed.length, 'attention-batches-help', t("上传受阻、上传失败、云端处理失败或已过期的批次数。可在「需处理事项」或「诊断记录」查看详情。")],
  ]) {
    const card = el('section', '', 'metric'), label = el('p', '', 'metric-label');
    label.append(el('span', title));
    card.append(label, el('div', String(value), 'number'));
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
  const storage = state.captureCapacity;
  let localStatus = t("运行正常");
  if (storage?.status === 'warning') localStatus = t("本地数据库及 WAL 已达 2 GiB");
  if (storage?.status === 'stopped') localStatus = t("存储容量不足，已暂停新增采集");
  setText($('#local-status'), localStatus);
  const processingLabels = [];
  if (state.batches.some(batch => batch.processingStatus === 'accumulating')) processingLabels.push(t("消息积累中"));
  if (state.batches.some(batch => batch.processingStatus === 'unknown')) processingLabels.push(t("整理状态待确认"));
  const deferred = state.batches.filter(batch => batch.status === 'deferred').length;
  if (deferred) processingLabels.push(t("等待入队：{0} 批次", deferred));
  if (retrying.length) processingLabels.push(t("等待重试：{0} 批次", retrying.length));
  if (expired.length) processingLabels.push(t("已过期：{0} 批次", expired.length));
  setText($('#upload-status'), config.paused ? t("已暂停") : joinText([t("自动上传中"), ...processingLabels]));
  setText($('#pause-overview'), config.paused ? t("恢复上传") : t("暂停上传"));
  setText($('#diagnostic-count'), String(state.cloudDiagnosticCount ?? 0));
  const attention = clear('#attention-list');
  for (const batch of failed.slice().reverse().slice(0, 4)) {
    const session = sessions.find(item => item.id === batch.sessionId), row = el('div', '', 'attention-row'), content = el('div', '', 'row-main');
    content.append(badge(batch.status), el('strong', session ? sessionTitle(session) : t("上传批次")));
    if (batch.status === 'expired') content.append(el('small', t("入队已满 7 天，已停止上传；本地轨迹仍保留。")));
    else if (batch.status !== 'blocked') content.append(el('small', errorText(batch.error) || t("云端处理失败，详情见诊断记录。")));
    row.append(content);
    if (session) row.append(button(t("查看会话 →"), () => openSession(session.id), 'text-button'));
    attention.append(row);
  }
  if (!failed.length) empty(attention, t("暂无需要处理的上传批次。"));
  const recent = clear('#recent-sessions');
  for (const session of sessions.slice().sort((a, b) => String(sessionStartedAt(b) ?? b.createdAt).localeCompare(String(sessionStartedAt(a) ?? a.createdAt))).slice(0, 5)) {
    const row = el('div', '', 'row'), label = el('div', '', 'row-main');
    label.append(el('strong', sessionTitle(session)), el('small', agentName(session.agentType) + ' · ' + session.cwd));
    row.append(label, button(t("查看 →"), () => openSession(session.id), 'text-button')); recent.append(row);
  }
  if (!sessions.length) empty(recent, t("暂无会话"));
  selectOverviewTab(overviewTab, false);
  if (overviewTab === 'diagnostics') return loadDiagnostics(diagnosticPage);
}
function renderProjects() {
  const select = $('#project-form select[name="agentType"]'), selected = select.value;
  select.replaceChildren();
  const placeholder = el('option', t("选择 Agent")); placeholder.value = ''; select.append(placeholder);
  const agents = new Map(adapters.filter(agent => agent.installed).map(agent => [agent.agentId, agent.name]));
  for (const [agentType, name] of agents) { const option = el('option', name); option.value = agentType; select.append(option); }
  select.value = agents.has(selected) ? selected : '';
  const report = pageNotifier();
  const loading = loadProjectOptions().catch(error => report(errorText(error.message), true));
  renderBindings();
  pollProjects();
  return loading;
}
function renderBindings() {
  const list = clear('#project-list'), bindings = (state.bindings ?? []).filter(scope => scope.spaceIds?.length);
  setText($('#binding-count'), bindings.length);
  if (bindings.length) list.append(projectBindingTable(bindings, adapters, openProjectSpaces,
    (scope, trigger) => changeHistory(scope, trigger, false), (scope, trigger) => changeHistory(scope, trigger, true)));
  else empty(list, t("暂无绑定关系"));
}
function pollProjects() {
  if (projectPoll) clearTimeout(projectPoll);
  projectPoll = undefined;
  if (pageName() !== 'projects' || !(state.bindings ?? []).some(({history}) => history?.uploading
    || ['pending', 'scanning'].includes(history?.status)
    || history?.automatic?.some(job => job.phase === 'scan' || job.phase === 'upload'))) return;
  projectPoll = setTimeout(async () => {
    projectPoll = undefined;
    const request = reloadRequest;
    try {
      const bindings = await api('/api/bind');
      if (pageName() !== 'projects' || request !== reloadRequest) return;
      state = { ...state, bindings }; renderBindings();
    } catch (error) { if (pageName() === 'projects' && request === reloadRequest) notify(errorText(error.message), true); }
    pollProjects();
  }, 2000);
}
function confirmHistoryUpload(scope) {
  const dialog = $('#history-upload-dialog');
  setText($('#history-upload-project'), scope.name);
  setText($('#history-upload-count'), t("{0} 条独立轨迹记录", scope.history.pending));
  dialog.returnValue = '';
  return new Promise(resolve => {
    dialog.addEventListener('close', () => resolve(dialog.returnValue === 'upload'), { once: true });
    dialog.showModal(); $('#history-upload-cancel').focus();
  });
}
async function changeHistory(scope, trigger, scan) {
  const report = pageNotifier();
  await action(trigger, async () => {
    if (!scan) {
      const bindings = await api('/api/bind');
      const current = bindings.find(item => item.id === scope.id);
      if (!current?.spaceIds?.length) throw new Error('当前绑定已变化，请刷新后重试');
      state = { ...state, bindings }; scope = current;
      if (!scope.history?.canUpload || scope.history.uploading) { renderBindings(); return; }
      const confirmCount = scope.history.historyUploadConfirmCount;
      if (!Number.isSafeInteger(confirmCount) || confirmCount <= 0) throw new Error('请重新打开 Viewer 更新后台后再上传');
      if (scope.history.pending > confirmCount && !await confirmHistoryUpload(scope)) { renderBindings(); return; }
    }
    setText(trigger, scan ? t("扫描中…") : t("上传中…"));
    scope.history = { ...scope.history, ...(scan ? { status: 'scanning' } : { uploading: true, canUpload: false, uploadError: undefined }) };
    pollProjects();
    let failure;
    try { await api(`/api/projects/${encodeURIComponent(scope.id)}/history${scan ? '/scan' : ''}`, {}); }
    catch (error) { failure = error.message; }
    try { state = { ...state, bindings: await api('/api/bind') }; }
    catch (error) { failure ??= error.message; }
    const current = state.bindings?.find(item => item.id === scope.id) ?? scope;
    if (failure) current.history = { ...current.history, uploading: false,
      ...(scan ? { status: 'failed', error: failure } : { uploadError: failure }) };
    failure ??= scan ? current.history?.error : current.history?.uploadError;
    report(failure ?? (scan ? t("历史会话扫描已执行。") : current.history?.uploading ? t("历史正在分批上传。") : t("历史上传已完成。")), !!failure);
    if (pageName() === 'projects') renderBindings();
    pollProjects();
  });
}
function openProjectSpaces(project, trigger) {
  const dialog = el('dialog', '', 'trace-drawer space-drawer'), header = el('header', '', 'drawer-header');
  attr(dialog, 'aria-labelledby', 'space-detail-title');
  const title = el('h2', `${agentName(project.agentType)} · ${project.name}`); title.id = 'space-detail-title';
  const body = el('div', '', 'drawer-body'), notice = el('p', '', 'notice'); notice.hidden = true; attr(notice, 'role', 'status'); attr(notice, 'aria-live', 'polite');
  header.append(title, button(t("关闭"), () => dialog.close(), 'secondary')); dialog.append(header, body);
  let spaces = [], active = true;
  const showNotice = (message, error = false) => { setText(notice, errorText(message)); notice.hidden = false; notice.className = error ? 'notice error' : 'notice'; };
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
      if (active) (body.querySelector('.space-icon-button') ?? header.querySelector('button')).focus();
    } catch (error) { if (active) showNotice(errorText(error.message), true); }
  };
  function renderSpaces() {
    body.replaceChildren(); body.append(notice);
    const group = el('details', '', 'space-binding-group'); group.open = true;
    group.append(el('summary', t("已绑定 {0} 个 Space", spaces.length)));
    if (spaces.length) {
      const list = el('ul', '', 'space-binding-list');
      for (const space of spaces) list.append(spaceBindingItem(space, copySpace, unbindSpace));
      group.append(list);
    } else group.append(el('p', t("暂无绑定的 Space。"), 'empty'));
    body.append(group);
  }
  body.append(el('p', t("正在读取 Space 列表…"), 'hint'));
  dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
  dialog.addEventListener('close', () => {
    active = false; dialog.remove();
    const current = [...document.querySelectorAll('.space-list-open')].find(button => button.getAttribute('data-scope-id') === project.id);
    (trigger?.isConnected ? trigger : current)?.focus();
  }, { once: true });
  document.body.append(dialog); dialog.showModal();
  api(`/api/projects/${encodeURIComponent(project.id)}/spaces`).then(result => { if (active) { spaces = result; renderSpaces(); } }).catch(error => {
    if (active) { body.replaceChildren(notice); showNotice(errorText(error.message), true); }
  });
}
function displayProjectOptions(agentType, projects) {
  const form = $('#project-form'), root = projectSelections.get(agentType);
  const bindings = (state.bindings ?? []).filter(scope => scope.agentType === agentType);
  projectOptions = projects.map(project => {
    const binding = bindings.find(scope => scope.root === project.root);
    return binding ? { ...project, name: agentType === 'doubao-work' ? project.name : binding.name, spaceIds: binding.spaceIds, bindingStatus: binding.spaceIds.length ? 'bound' : 'unbound' } : project;
  });
  const options = [el('option', !agentType ? t("先选择 Agent") : projects.length ? t("选择本地项目") : projectCache.has(agentType) ? t("未发现项目") : t("正在读取项目…"))];
  options[0].value = '';
  for (const project of projectOptions) {
    const option = el('option', t('{0} · {1}{2}', project.name, project.root, project.spaceIds?.length ? t('（已绑定）') : ''));
    option.value = project.root; options.push(option);
  }
  const select = form.elements.root;
  // An ordinary redraw must not clear the list or interrupt the current selection.
  if (select.children.length !== options.length || options.some((option, index) => option.value !== select.children[index]?.value || option.textContent !== select.children[index]?.textContent))
    select.replaceChildren(...options);
  select.disabled = !projectOptions.length;
  select.value = projectOptions.some(project => project.root === root) ? root : '';
  updateProjectSelection();
}
async function loadProjectOptions(refresh = false) {
  const form = $('#project-form'), agentType = form.elements.agentType.value;
  if (projectAgent) projectSelections.set(projectAgent, form.elements.root.value);
  if (agentType !== projectAgent) { form.elements.spaceId.value = ''; form.elements.spaceName.value = ''; resetProjectDomain(); }
  projectAgent = agentType;
  const request = ++projectLoad;
  displayProjectOptions(agentType, projectCache.get(agentType) ?? []);
  if (!agentType || (!refresh && projectCache.has(agentType))) return;
  try {
    let loading = projectRequests.get(agentType);
    if (!loading) {
      loading = api(`/api/projects?agentType=${encodeURIComponent(agentType)}${refresh ? '&refresh=1' : ''}`)
        .then(projects => { projectCache.set(agentType, projects); return projects; })
        .finally(() => projectRequests.delete(agentType));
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
function setProjectSpaceMode(mode) {
  if (projectSaving) return;
  projectSpaceMode = mode;
  const create = mode === 'create';
  $('#space-create-field').hidden = !create;
  $('#space-bind-field').hidden = create;
  $('#space-domain-field').hidden = !create;
  $('#project-space-entry').classList.toggle('binding-existing', !create);
  for (const [id, active] of [['#space-mode-create', create], ['#space-mode-bind', !create]]) {
    attr($(id), 'aria-selected', String(active));
    $(id).tabIndex = active ? 0 : -1;
  }
  attr($('#project-space-panel'), 'aria-labelledby', create ? 'space-mode-create' : 'space-mode-bind');
  updateProjectSelection();
}
function projectDomain() {
  const value = $('#project-form').elements.domain.value;
  if (['编程', '办公'].includes(value)) return value;
  return value === 'custom' && customProjectDomain && Array.from(customProjectDomain).length <= 24 ? customProjectDomain : '';
}
function resetProjectDomain() {
  customProjectDomain = ''; projectDomainSelection = '';
  $('#project-form').elements.domain.value = '';
  setText($('#project-domain-custom-option'), t("自定义…"));
}
function updateCustomDomain() {
  const value = $('#domain-custom-name').value.trim();
  const error = !value ? t("请输入 Domain 名称。") : Array.from(value).length > 24 ? t("Domain 名称不能超过 24 个字符。") : '';
  $('#domain-custom-confirm').disabled = !!error;
  setText($('#domain-custom-error'), error);
  $('#domain-custom-error').hidden = !error;
  return error ? '' : value;
}
function openCustomDomain() {
  if (projectSaving || projectSpaceMode !== 'create' || $('#domain-custom-dialog').open) return;
  $('#domain-custom-name').value = customProjectDomain;
  updateCustomDomain();
  $('#domain-custom-dialog').showModal();
  $('#domain-custom-name').focus();
  updateProjectSelection();
}
function updateProjectSelection() {
  const form = $('#project-form'), project = projectOptions.find(project => project.root === form.elements.root.value);
  const blocked = project && ['creating', 'uncertain'].includes(project.bindingStatus);
  const create = projectSpaceMode === 'create';
  form.elements.agentType.disabled = projectSaving;
  form.elements.root.disabled = projectSaving || !projectOptions.length;
  form.elements.spaceName.disabled = projectSaving || !project || !!blocked || !create;
  form.elements.spaceId.disabled = projectSaving || !project || !!blocked || create;
  form.elements.domain.disabled = projectSaving || !project || !!blocked || !create;
  form.elements.domain.required = create;
  $('#project-domain-edit').hidden = form.elements.domain.value !== 'custom' || !customProjectDomain;
  $('#project-domain-edit').disabled = form.elements.domain.disabled;
  form.elements.spaceName.required = create;
  form.elements.spaceId.required = !create;
  for (const id of ['#space-mode-create', '#space-mode-bind']) $(id).disabled = projectSaving;
  const value = create ? form.elements.spaceName.value : form.elements.spaceId.value;
  form.querySelector('button[type="submit"]').disabled = projectSaving || !project || !!blocked || !value.trim() || create && (!projectDomain() || $('#domain-custom-dialog').open);
  setText($('#project-submit-label'), projectSaving ? create ? t("正在创建…") : t("正在绑定…") : create ? t("新建并绑定") : t("绑定 Space"));
  setText($('#project-space-help'), blocked ? t("空间创建结果尚待确认，暂不可绑定。") : '');
  $('#project-space-help').hidden = !blocked;
  $('#project-directory').hidden = !project;
  setText($('#project-directory'), project?.root ?? '');
}
function projectSpaceLimitReached(input) {
  const binding = state.bindings.find(scope => scope.agentType === input.agentType && scope.root === input.root);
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
    await api('/api/projects', input);
    // Creation is already committed; a failed refresh must not offer to create again.
    if (dialog.open) dialog.close();
    const form = $('#project-form');
    if (input.spaceName !== undefined) { form.elements.spaceName.value = ''; resetProjectDomain(); }
    else form.elements.spaceId.value = '';
    report(input.spaceName !== undefined ? t("Space 已创建并绑定，已保存到本地。") : t("项目与 Space 已绑定并保存到本地。"));
    void reload().catch(error => {
      if (!projectSaving) report(t("Space 已绑定并保存到本地，但刷新失败：{0}，请点击刷新查看。", errorText(error.message)), true);
    });
  } catch (error) {
    if (dialog.open) dialog.close();
    if (error.message.includes('单个项目绑定空间不能超过20个')) window.alert(String(t("单个项目绑定空间不能超过20个")));
    if (error.spaceId) {
      projectSaving = false;
      $('#project-form').elements.spaceId.value = error.spaceId;
      setProjectSpaceMode('bind');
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
    (submit.disabled ? form.elements[projectSpaceMode === 'create' ? 'spaceName' : 'spaceId'] : submit).focus();
  }
}
function traceDate(value) { return value ? formatDate(value) : t("原始时间缺失"); }
function traceAgent() { return $('#session-filters select[name="agent"]').value; }
function agentName(id) { return adapters.find(agent => agent.agentId === id || agent.id === id)?.name ?? id; }
function traceGroups() { return traceScopeGroups(state, traceAgent()); }
function traceFilter() { return { project: selectedProject, query: $('#trace-search').value, ...traceDates }; }
function renderTraceBreadcrumb(session) {
  const breadcrumb = clear('#trace-breadcrumb');
  breadcrumb.append(el('span', t("会话轨迹")));
  if (!session) return;
  const group = traceScopeGroups(state, session.agentType).find(group => group.sessions.some(item => item.id === session.id));
  breadcrumb.append(el('span', '/', 'hint'), el('span', agentName(session.agentType)), el('span', '/', 'hint'), el('span', group?.name ?? t("未归属项目")));
}
function clearSelectedSession(message = t("此范围暂无符合条件的会话")) {
  selectedSession = null; tracePage = 1; sessionRequest++;
  const detail = clear('#session-detail'); delete detail.dataset.loading; detail.className = 'empty'; detail.append(el('p', message));
  detail.append(button(t("清除时间和搜索条件"), () => { traceTime = 'all'; traceDates = { from: '', to: '' }; $('#trace-time').value = 'all'; $('#trace-search').value = ''; $('#trace-date-range').hidden = true; renderSessions(); }, 'text-button'));
  renderTraceBreadcrumb();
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
    }, `trace-project-option${selectedProject === id ? ' selected' : ''}`);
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
  select.value = agents.includes(selectedAgent) ? selectedAgent : '';
  const groups = traceGroups();
  if (selectedProject !== undefined && !groups.some(group => group.id === selectedProject)) { selectedProject = undefined; clearSelectedSession(); }
  renderTraceProjects();
  const sessions = traceScopeSessions(groups, traceFilter()), list = clear('#session-list');
  setText($('#trace-session-count'), t("{0} 个会话", sessions.length));
  for (const session of sessions) {
    const row = button('', () => openSession(session.id), `trace-session-row${selectedSession === session.id ? ' selected' : ''}`);
    attr(row, 'aria-current', String(selectedSession === session.id));
    row.append(el('strong', sessionTitle(session)));
    const group = groups.find(group => group.sessions.some(item => item.id === session.id));
    const sources = [!traceAgent() ? agentName(session.agentType) : '', selectedProject === undefined ? group?.name : ''].filter(Boolean);
    if (sources.length) row.append(el('small', joinText(sources), 'trace-session-source'));
    const meta = el('small', '', 'trace-session-meta'); meta.append(el('span', t("{0} 轮", Number(session.turnCount) || 0)), el('span', t("最近更新 {0}", traceDate(sessionUpdatedAt(session))))); row.append(meta); list.append(row);
  }
  if (!sessions.length) { empty(list, t("没有匹配的会话")); clearSelectedSession(); return; }
  if (!sessions.some(session => session.id === selectedSession)) {
    clearSelectedSession();
    if (load) void openSession(sessions[0].id);
  } else renderTraceBreadcrumb(sessions.find(session => session.id === selectedSession));
}
async function openSession(id, pageNumber = 1) {
  const project = projectSessionGroups(state).find(group => group.sessions.some(session => session.id === id));
  if (!project) { clearSelectedSession(t("该会话已不可用")); return; }
  const session = project.sessions.find(item => item.id === id);
  if (pageName() !== 'sessions') {
    $('#session-filters select[name="agent"]').replaceChildren();
    const option = el('option', agentName(session.agentType)); option.value = session.agentType; $('#session-filters select[name="agent"]').append(option);
    selectedProject = project.id; traceProjectMemory.set(session.agentType, project.id);
    traceTime = 'all'; traceDates = { from: '', to: '' }; $('#trace-time').value = 'all'; $('#trace-search').value = ''; $('#trace-date-range').hidden = true;
    selectedSession = id; showPage('sessions');
  }
  selectedSession = id; tracePage = pageNumber;
  renderSessions(false);
  if (selectedSession !== id) return;
  const request = ++sessionRequest;
  const target = clear('#session-detail'); target.className = 'empty'; target.dataset.loading = 'true'; setText(target, t("正在读取轮次…"));
  try {
    const detail = await api(`/api/sessions/${encodeURIComponent(id)}?page=${pageNumber}&size=10&unit=turn`);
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
  renderTraceBreadcrumb(session);
  const header = el('div', '', 'trace-reading-heading'), heading = el('div');
  heading.append(el('h2', sessionTitle(session)), el('p', t("{0} · {1} · {2} 轮", agentName(session.agentType), traceDate(sessionStartedAt(session)), detail.total ?? 0), 'hint'));
  const metadata = el('details', '', 'trace-session-info'); metadata.append(el('summary', t("会话信息 ⓘ")));
  info(metadata, [[t("宿主会话 ID"), session.nativeSessionId], [t("目录"), session.cwd], [t("原始开始时间"), traceDate(sessionStartedAt(session))]]);
  header.append(heading, metadata); target.append(header);
  const toolbar = el('div', '', 'trace-reading-toolbar');
  const expand = button(t("展开全部执行过程"), () => {
    const items = [...target.querySelectorAll('.trace-execution')], open = items.some(item => !item.open);
    for (const item of items) item.open = open;
    setText(expand, open ? t("收起全部执行过程") : t("展开全部执行过程"));
  }, 'text-button'); toolbar.append(el('span', t("对话记录")), expand); target.append(toolbar);
  const total = detail.total ?? 0, size = detail.size ?? 10, current = detail.page ?? tracePage, pages = Math.max(1, Math.ceil(total / size));
  for (const [index, group] of (detail.groups ?? []).entries()) {
    const number = group.roundNumber ?? ((current - 1) * size + index + 1);
    const startedAt = Object.hasOwn(group, 'startedAt') ? group.startedAt : traceChatTime(group.traces[0] ?? {});
    target.append(taskTurnInline(group, number, traceDate(startedAt)));
  }
  const syncExpansion = () => { const items = [...target.querySelectorAll('.trace-execution')]; setText(expand, items.length && items.every(item => item.open) ? t("收起全部执行过程") : t("展开全部执行过程")); };
  for (const item of target.querySelectorAll('.trace-execution')) item.addEventListener('toggle', syncExpansion);
  expand.hidden = !target.querySelector('.trace-execution');
  if (!detail.groups?.length) empty(target, t("此会话暂无可展示轮次。"));
  if (pages > 1) {
    const pager = el('div', '', 'pagination'), previous = button(t("← 上一页"), () => openSession(selectedSession, current - 1)), next = button(t("下一页 →"), () => openSession(selectedSession, current + 1));
    previous.disabled = current <= 1; next.disabled = current >= pages;
    pager.append(previous, el('span', t("第 {0} / {1} 页 · {2} 轮", current, pages, total)), next); target.append(pager);
  }
}

function agentActionMessage(agent, operation) {
  const status = { install: t("已安装"), repair: t("已更新"), uninstall: t("已卸载") }[operation];
  const next = operation === 'uninstall' ? t("请重启 Agent。") : agent.id === 'prime-agent'
    ? t("请重启或执行 /reload。") : agent.id === 'deepseek-harness'
      ? t("重启 DSH 后生效。") : agent.id === 'codex-cli'
      ? t("请重新加载，并在 /hooks 启用 MemOS。") : t("请重新加载 Agent。");
  return t("{0} 接入{1}。{2}", agent.name ?? agent.id, status, next);
}
function agentUsageNotes(agent) {
  const notes = {
    'codex-cli': [t("在 /hooks 中信任并启用 MemOS。")],
    'cursor-cli': [t("需开启 transcripts；首条请求可能没有记忆概览。")],
    'copilot-cli': [t("无法自动注入时，可通过 Skill 检索记忆。")],
    'grok-build': [t("首条请求无记忆概览，可通过 Skill 检索。")],
    'kimi-code': [t("适用于新版 Kimi；Agent 与本地服务须同机运行。")],
    'trae': [t("仅支持国内桌面版；会话记录可能不完整。")],
    'antigravity-cli': [t("空间管理需要宿主提供可验证的当前轮身份。")],
    'devin-cli': [t("会话记录可能不包含完整回复。")],
    'codebuddy-cli': [t("Windows 需安装 Git Bash。")],
    'opencode-v1': [t("需匹配宿主主版本；v1、v2 不能同时启用。")],
    'opencode-v2': [t("需匹配宿主主版本；v1、v2 不能同时启用。")],
    'cline-cli': [t("仅支持单会话 CLI，不支持多会话 Hub。")],
    'prime-agent': [t("原生终端通过 Skill 按需检索记忆。")],
  };
  return agent.limitations?.length ? notes[agent.id] ?? agent.limitations.map(errorText) : [];
}
async function changeAdapter(agent, operation, notice, skillDirectory) {
  const generation = noticeGeneration;
  const current = () => pageName() === 'agents' && generation === noticeGeneration;
  const label = { install: t("安装"), repair: t("更新"), uninstall: t("卸载") }[operation];
  if (current()) notifyAgent(t("{0} 接入正在{1}…", agent.name ?? agent.id, label), false, notice);
  try {
    await api(`/api/adapters/${encodeURIComponent(agent.id)}/${operation}`, skillDirectory === undefined ? {} : { skillDirectory });
  } catch (error) {
    if (current()) notifyAgent(t("{0} 接入{1}失败：{2}", agent.name ?? agent.id, label, errorText(error.message)), true, notice);
    return;
  }
  if (current()) notifyAgent(agentActionMessage(agent, operation));
  try { await reload(); }
  catch (error) { if (current()) notifyAgent(t("{0} 接入{1}已完成，刷新失败：{2}", agent.name ?? agent.id, label, errorText(error.message)), true); }
}

async function renderAgents() {
  const request = reloadRequest, available = await api('/api/adapters');
  if (pageName() !== 'agents' || request !== reloadRequest) return;
  adapters = available;
  const list = clear('#agent-list');
  for (const agent of adapters) {
    const card = el('section', '', 'card'), heading = el('div', '', 'agent-title'); heading.append(el('h2', agent.name ?? agent.id), badge(agent.installed ? 'installed' : 'unverified', agent.installed ? t("已适配") : t("未适配"))); card.append(heading);
    info(card, [[t("宿主检测"), agent.detected ? t("已检测到") : t("未检测到")], [t("探测版本"), agent.version], [t("适配版本"), Array.isArray(agent.versions) ? joinText(agent.versions, ', ') : JSON.stringify(agent.versions ?? null)], [t("兼容核对"), agent.support === 'version-matched' ? t("版本匹配") : agent.support === 'not-detected' ? t("未检测到宿主") : t("待核实")]]);
    const usageNotes = agentUsageNotes(agent);
    if (usageNotes.length) {
      const notes = el('details', '', 'detail'), items = el('ul', '', 'agent-notes');
      for (const text of usageNotes) items.append(el('li', text));
      notes.append(el('summary', t("使用提示")), items); card.append(notes);
    }
    let skillDirectory;
    if (agent.id === 'qwenwork-cn' && !agent.installed) {
      const label = el('label', t("千问办公个人 Skill 目录"));
      skillDirectory = el('input'); skillDirectory.type = 'text'; skillDirectory.name = 'skillDirectory';
      attr(skillDirectory, 'aria-label', t("千问办公个人 Skill 目录"));
      attr(skillDirectory, 'placeholder', t("填写千问办公当前账号的目录绝对路径"));
      label.append(skillDirectory);
      card.append(label, el('p', t("当前版本需手动指定一次宿主提供的路径；目录尚不存在也可安装，后续更新自动沿用。"), 'muted'));
    }
    const controls = el('div', '', 'actions'), notice = el('div', '', 'notice');
    notice.hidden = true; attr(notice, 'role', 'status'); attr(notice, 'aria-live', 'polite');
    for (const [label, operation] of agent.installed ? [[t("更新接入配置"), 'repair'], [t("卸载 MemOS 接入"), 'uninstall']] : [[t("安装 MemOS 接入"), 'install']]) {
      controls.append(button(label, () => changeAdapter(agent, operation, notice, skillDirectory?.value), operation === 'install' ? '' : 'secondary'));
    }
    card.append(controls, notice); list.append(card);
  }
  if (!adapters.length) empty(list, t("未加载 Agent 配置"));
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
  form.elements.userId.value = config.userId ?? '';
  form.elements.historyUploadConfirmCount.value = config.historyUploadConfirmCount ?? '';
  form.elements.historyLookbackUnit.value = config.historyLookback.unit;
  form.elements.historyLookbackCount.value = config.historyLookback.count;
  form.elements.historyLookbackCount.max = config.historyLimits[config.historyLookback.unit];
  form.elements.historyTurnLimit.value = config.historyTurnLimit;
  form.elements.historyTurnLimit.max = config.historyLimits.turns;
  setText($('#history-upload-settings-hint'), t("新绑定的 Space 会自动上传所选范围内最近完成的对话，最多回溯 {0} 个月。", config.historyLimits.months));
  clearSavedKey = false;
  keyVisibilityRequest++; revealedSavedKey = null;
  form.elements.apiKey.value = '';
  form.elements.apiKey.placeholder = config.keyConfigured ? '*****' : '';
  updateApiKeyVisibility();
  $('#clear-api-key').disabled = !config.keyConfigured;
}
function openSettings(trigger = $('#open-settings')) {
  return action(trigger, async () => {
    // A direct visit to the example memories page has not loaded server configuration yet.
    if (!config.historyLimits) config = await api('/api/config');
    if (!config.historyLimits) throw new Error('后台服务版本已过期，请重新打开 Viewer 更新服务。');
    settingsTrigger = trigger;
    renderSettings(); setText($('#config-notice'), '');
    if (!$('#settings-dialog').open) $('#settings-dialog').showModal();
  });
}
function selectOverviewTab(name, load = true) {
  overviewTab = name;
  $('#overview-summary').hidden = name !== 'summary'; $('#overview-diagnostics').hidden = name !== 'diagnostics';
  for (const [id, value] of [['#overview-summary-tab', 'summary'], ['#overview-diagnostics-tab', 'diagnostics']]) {
    attr($(id), 'aria-selected', String(value === name)); attr($(id), 'tabindex', value === name ? '0' : '-1');
  }
  if (name !== 'diagnostics') diagnosticListRequest++;
  if (load && name === 'diagnostics') return loadDiagnostics(1);
}
async function loadDiagnostics(page = 1) {
  const request = ++diagnosticListRequest, endpoint = $('#diagnostic-filter').value || '';
  setText($('#diagnostic-total'), t("正在读取…"));
  clear('#diagnostic-pagination');
  const table = clear('#diagnostics'), loading = el('tr'), cell = el('td', t("正在读取云服务调用错误…")); attr(cell, 'colspan', '5'); loading.append(cell); table.append(loading);
  try {
    const result = await api('/api/diagnostics?endpoint=' + encodeURIComponent(endpoint) + '&page=' + page + '&size=20');
    if (request !== diagnosticListRequest || pageName() !== 'overview' || overviewTab !== 'diagnostics') return;
    diagnosticPage = result.page;
    table.replaceChildren(); setText($('#diagnostic-total'), t("共 {0} 条失败记录", result.total));
    for (const record of result.items) {
      const row = el('tr'), operation = el('td'), summary = el('td');
      row.append(el('td', formatDate(record.lastSeenAt), 'diagnostic-time'));
      operation.append(el('strong', cloudOperations[record.endpoint] ?? record.endpoint));
      summary.append(el('strong', errorText(record.message)), el('small', [record.context?.agentType, record.context?.projectName].filter(Boolean).join(' · ') || t("空间管理操作")));
      row.append(operation, summary, el('td', String(record.occurrences)));
      const actionCell = el('td');
      actionCell.append(button(t("查看 →"), () => openDiagnostic(record.id), 'text-button'));
      row.append(actionCell); table.append(row);
    }
    if (!result.items.length) { const row = el('tr'), td = el('td', t("暂无云服务调用失败记录。"), 'empty'); attr(td, 'colspan', '5'); row.append(td); table.append(row); }
    const pagination = clear('#diagnostic-pagination'), pages = Math.max(1, Math.ceil(result.total / result.size));
    if (pages > 1) {
      const bar = el('div', '', 'pagination'), prev = button(t("← 上一页"), () => loadDiagnostics(page - 1)), next = button(t("下一页 →"), () => loadDiagnostics(page + 1));
      prev.disabled = page <= 1; next.disabled = page >= pages; bar.append(prev, el('span', t("第 {0} / {1} 页", page, pages)), next); pagination.append(bar);
    }
  } catch (error) {
    if (request === diagnosticListRequest && pageName() === 'overview' && overviewTab === 'diagnostics') {
      table.replaceChildren(); const row = el('tr'), td = el('td', t("诊断记录读取失败：{0}", errorText(error.message))); attr(td, 'colspan', '5'); row.append(td); table.append(row);
      setText($('#diagnostic-total'), t("读取失败"));
    }
  }
}
async function openDiagnostic(id) {
  diagnosticTrigger = document.activeElement;
  const dialog = $('#diagnostic-dialog'), target = clear('#diagnostic-detail'), request = ++diagnosticRequest;
  selectedDiagnostic = null; $('#copy-diagnostic').hidden = true;
  target.append(el('p', t("正在读取错误详情…"), 'hint'));
  if (!dialog.open) dialog.showModal();
  try {
    const record = await api('/api/diagnostics/' + encodeURIComponent(id));
    if (request !== diagnosticRequest || !dialog.open) return;
    selectedDiagnostic = record; target.replaceChildren(cloudDiagnosticDetail(record)); $('#copy-diagnostic').hidden = false;
  } catch (error) {
    if (request === diagnosticRequest && dialog.open) target.replaceChildren(el('p', t("错误详情读取失败：{0}", errorText(error.message)), 'notice error'));
  }
}
async function toggleUpload() {
  const report = pageNotifier();
  await api('/api/config', { paused: !config.paused }, 'PUT'); await reload();
  report(config.paused ? t("上传已暂停。采集继续保留在本地。") : t("已恢复自动上传。暂停期间的轮次可在项目页手动上传。"));
}

window.addEventListener('hashchange', () => {
  clearNotices(); const report = pageNotifier();
  window.scrollTo({ top: 0 }); return reload().catch(error => report(errorText(error.message), true));
});
document.querySelectorAll('[data-page]').forEach((node) => node.addEventListener('click', () => showPage(node.dataset.page)));
$('#refresh').addEventListener('click', (event) => {
  if (event.currentTarget.disabled) return;
  return action(event.currentTarget, async () => {
    if (pageName() === 'memories') {
      const report = pageNotifier(), request = ++reloadRequest;
      setText($('#refresh-label'), t("刷新中…"));
      try {
        const next = await loadMemories();
        if (request !== reloadRequest || pageName() !== 'memories') return;
        memories = next; report(t("示例数据已刷新。")); renderMemories();
      } finally { setText($('#refresh-label'), t("刷新")); }
      return;
    }
    if (pageName() === 'projects') await loadProjectOptions(true);
    await reload();
    if (pageName() === 'sessions' && selectedSession) await openSession(selectedSession, tracePage);
  });
});
for (const [selector, event] of [['#memory-search', 'input'], ['#memory-project', 'change']]) {
  $(selector).addEventListener(event, () => { memoryPage = 1; renderMemories(); });
}
$('#close-memory').addEventListener('click', () => $('#memory-dialog').close());
$('#memory-dialog').addEventListener('close', () => {
  const trigger = [...document.querySelectorAll('.memory-topic')].find(node => node.dataset.memoryId === selectedMemory);
  selectedMemory = undefined;
  if (pageName() === 'memories') (trigger ?? (memoryTrigger?.isConnected ? memoryTrigger : $('#memory-search'))).focus();
  memoryTrigger = undefined;
});
$('#pause-overview').addEventListener('click', (event) => action(event.currentTarget, toggleUpload));
$('#project-form select[name="agentType"]').addEventListener('change', () => { const report = pageNotifier(); void loadProjectOptions().catch(error => report(errorText(error.message), true)); });
$('#project-form select[name="root"]').addEventListener('change', () => {
  const form = $('#project-form'); form.elements.spaceId.value = ''; form.elements.spaceName.value = ''; resetProjectDomain(); updateProjectSelection();
});
for (const [id, mode] of [['#space-mode-create', 'create'], ['#space-mode-bind', 'bind']]) {
  $(id).addEventListener('click', () => setProjectSpaceMode(mode));
  $(id).addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key) || projectSaving) return;
    event.preventDefault();
    const next = event.key === 'Home' ? 'create' : event.key === 'End' ? 'bind' : mode === 'create' ? 'bind' : 'create';
    setProjectSpaceMode(next); $(next === 'create' ? '#space-mode-create' : '#space-mode-bind').focus();
  });
}
$('#project-form select[name="domain"]').addEventListener('change', () => {
  const selected = $('#project-form').elements.domain.value;
  if (selected === 'custom') openCustomDomain();
  else { projectDomainSelection = selected; updateProjectSelection(); }
});
$('#project-domain-edit').addEventListener('click', openCustomDomain);
$('#domain-custom-name').addEventListener('input', updateCustomDomain);
$('#domain-custom-form').addEventListener('submit', event => {
  event.preventDefault();
  const value = updateCustomDomain();
  if (!value || projectSaving || !$('#domain-custom-dialog').open) return;
  customProjectDomain = value; projectDomainSelection = 'custom';
  $('#project-form').elements.domain.value = 'custom';
  setText($('#project-domain-custom-option'), t("自定义：{0}", value));
  $('#domain-custom-dialog').close();
});
$('#domain-custom-cancel').addEventListener('click', () => $('#domain-custom-dialog').close());
$('#domain-custom-dialog').addEventListener('close', () => {
  $('#project-form').elements.domain.value = projectDomainSelection;
  updateProjectSelection();
  $('#project-form').elements.domain.focus();
});
$('#project-form').addEventListener('input', updateProjectSelection);
$('#project-form').addEventListener('submit', async (event) => {
  event.preventDefault(); const form = event.currentTarget;
  const dialog = $('#space-create-dialog');
  if (projectSaving || dialog.open) return;
  const project = projectOptions.find(project => project.root === form.elements.root.value);
  if (!project || !form.elements.agentType.value || ['creating', 'uncertain'].includes(project.bindingStatus)) return;
  const create = projectSpaceMode === 'create', value = (create ? form.elements.spaceName.value : form.elements.spaceId.value).trim();
  const domain = create ? projectDomain() : '';
  if (!value || create && (!domain || $('#domain-custom-dialog').open)) return;
  const input = { name: project.name, root: project.root, agentType: form.elements.agentType.value, ...(create ? { spaceName: value, domain } : { spaceId: value }) };
  if (projectSpaceLimitReached(input)) return;
  if (!create) return saveProjectBinding(input);
  pendingProjectBinding = input;
  setText($('#space-confirm-name'), value);
  setText($('#space-confirm-domain'), form.elements.domain.value !== 'custom' ? t(domain) : domain);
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
$('#trace-date-cancel').addEventListener('click', () => { $('#trace-time').value = traceTime; $('#trace-date-range').hidden = true; setText($('#trace-date-error'), ''); });
document.addEventListener('click', event => { if (!$('#trace-project-picker').contains(event.target)) $('#trace-project-picker').open = false; });
document.addEventListener('keydown', event => { if (event.key === 'Escape') { $('#trace-project-picker').open = false; $('#trace-date-cancel').click(); } });
$('#config-form').addEventListener('submit', (event) => {
  event.preventDefault(); const form = event.currentTarget;
  return action(form.querySelector('button[type="submit"]'), async () => {
    try {
      const body = {
        historyUploadConfirmCount: Number(form.elements.historyUploadConfirmCount.value),
        historyLookback: { count: Number(form.elements.historyLookbackCount.value), unit: form.elements.historyLookbackUnit.value },
        historyTurnLimit: Number(form.elements.historyTurnLimit.value),
      };
      if (form.elements.apiKey.value && form.elements.apiKey.value !== revealedSavedKey || clearSavedKey) {
        body.apiKey = form.elements.apiKey.value;
        body.authMode = 'token';
      }
      config = await api('/api/config', body, 'PUT');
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
$('#connection-settings').addEventListener('click', event => openSettings(event.currentTarget));
$('#close-settings').addEventListener('click', () => $('#settings-dialog').close());
$('#settings-dialog').addEventListener('close', () => {
  keyVisibilityRequest++; revealedSavedKey = null;
  $('#config-form').elements.apiKey.value = ''; updateApiKeyVisibility();
  settingsTrigger?.focus();
});
$('#close-diagnostic').addEventListener('click', () => $('#diagnostic-dialog').close());
$('#diagnostic-dialog').addEventListener('close', () => { diagnosticRequest++; selectedDiagnostic = null; diagnosticTrigger?.focus(); });
for (const [id, name] of [['#overview-summary-tab', 'summary'], ['#overview-diagnostics-tab', 'diagnostics']]) {
  $(id).addEventListener('click', () => { void selectOverviewTab(name); });
  $(id).addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault(); const next = event.key === 'Home' ? 'summary' : event.key === 'End' ? 'diagnostics' : name === 'summary' ? 'diagnostics' : 'summary';
    void selectOverviewTab(next); $(next === 'summary' ? '#overview-summary-tab' : '#overview-diagnostics-tab').focus();
  });
}
$('#view-diagnostics').addEventListener('click', () => { void selectOverviewTab('diagnostics'); });
$('#diagnostic-filter').addEventListener('change', () => { void loadDiagnostics(1); });
$('#copy-diagnostic').addEventListener('click', event => action(event.currentTarget, async () => {
  const report = pageNotifier();
  if (selectedDiagnostic) { await navigator.clipboard.writeText(JSON.stringify(selectedDiagnostic, null, 2)); report(t("错误详情已复制。")); }
}));
$('#export-diagnostics').addEventListener('click', event => action(event.currentTarget, async () => {
  const records = await api('/api/diagnostics/export');
  const blob = new Blob([JSON.stringify(records, null, 2)], { type: 'application/json' }), url = URL.createObjectURL(blob), link = el('a');
  link.href = url; link.download = 'memos-project-memory-diagnostics.json'; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
}));

reload().catch((error) => { setText($('#connection'), serviceError ? t("后台服务需更新") : t("本地服务连接失败")); $('#connection').className = 'badge error'; notify(errorText(error.message), true); });
