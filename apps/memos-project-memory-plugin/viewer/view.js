import { t, setText, attr, joinText, dateText } from './i18n.js';
export { t, setText, attr, joinText, dateText, errorText, initTranslations } from './i18n.js';

export function el(tag, text = '', className = '') {
  const element = document.createElement(tag);
  setText(element, text);
  if (className) element.className = className;
  return element;
}

export function renderTopicMarkdown(container, tokens) {
  container.replaceChildren();
  const stack = [container];
  function appendTokens(items) {
    for (const token of items) {
      if (token.hidden) continue;
      const parent = stack.at(-1);
      if (token.nesting === -1) {
        stack.pop();
      } else if (token.nesting === 1) {
        // Tags come from the Markdown parser with raw HTML disabled. Copy only supported attributes.
        const node = el(token.tag);
        if (token.tag === 'a') {
          const href = token.attrGet('href');
          if (/^(?:https?:\/\/|mailto:)/i.test(href)) {
            node.setAttribute('href', href);
            node.setAttribute('target', '_blank');
            node.setAttribute('rel', 'noopener noreferrer');
          }
          const title = token.attrGet('title');
          if (title) node.setAttribute('title', title);
        } else if (token.tag === 'ol') {
          const start = token.attrGet('start');
          if (start) node.setAttribute('start', start);
        } else if (token.tag === 'th' || token.tag === 'td') {
          const align = /^text-align:(left|center|right)$/.exec(token.attrGet('style'))?.[1];
          if (align) node.setAttribute('data-align', align);
        }
        parent.append(node);
        stack.push(node);
      } else if (token.type === 'inline') {
        appendTokens(token.children);
      } else if (token.type === 'fence' || token.type === 'code_block') {
        const pre = el('pre');
        pre.append(el('code', token.content));
        parent.append(pre);
      } else if (token.type === 'code_inline') {
        parent.append(el('code', token.content));
      } else if (token.type === 'softbreak' || token.type === 'hardbreak') {
        parent.append(el('br'));
      } else if (token.type === 'hr') {
        parent.append(el('hr'));
      } else if (token.type === 'text' || token.type === 'image') {
        parent.append(document.createTextNode(token.content));
      }
    }
  }
  appendTokens(tokens);
}

const selectMenus = new WeakMap();
let selectMenuId = 0;

export function setSelectValue(select, value) {
  select.value = value;
  selectMenus.get(select)?.refresh();
}

export function focusSelect(select) {
  (selectMenus.get(select)?.trigger ?? select).focus();
}

function renderSelectLabel(target, option) {
  const name = option?.getAttribute('data-option-name');
  if (!name) { setText(target, option?.label ?? ''); return; }
  const label = el('span', '', 'dropdown-option-label');
  label.append(el('span', name, 'dropdown-option-name'), el('small', option.getAttribute('data-option-detail'), 'dropdown-option-detail'));
  const group = option.closest('optgroup');
  if (group && target.classList.contains('dropdown-value'))
    label.prepend(el('span', group.label, 'dropdown-source'));
  target.replaceChildren(label);
}

export function enhanceSelect(select) {
  if (typeof HTMLSelectElement === 'undefined' || !(select instanceof HTMLSelectElement) || selectMenus.has(select)) return;
  const labels = [...select.labels];
  const wrapper = el('span', '', 'viewer-select');
  const trigger = el('button', '', 'dropdown-trigger');
  const text = el('span', '', 'dropdown-value');
  const menu = el('div', '', 'dropdown-surface dropdown-menu');
  menu.id = `viewer-select-options-${++selectMenuId}`;
  menu.setAttribute('role', 'listbox');
  menu.setAttribute('popover', 'auto');
  trigger.type = 'button';
  trigger.setAttribute('role', 'combobox');
  trigger.setAttribute('aria-controls', menu.id);
  trigger.setAttribute('aria-expanded', 'false');
  trigger.append(text);
  wrapper.append(trigger, menu);
  select.before(wrapper);
  select.hidden = true;

  let entries = [], active = -1, search = '', lastKey = 0;
  const isOpen = () => menu.matches(':popover-open');
  const enabled = option => !option.hidden && !option.disabled && !option.closest('optgroup')?.disabled;

  function position() {
    const bounds = trigger.getBoundingClientRect();
    if (!bounds.width || bounds.bottom <= 0 || bounds.top >= window.innerHeight) { menu.hidePopover(); return; }
    const inset = 8, gap = 6;
    const width = Math.min(Math.max(bounds.width, 160), window.innerWidth - inset * 2);
    const above = bounds.top - gap - inset, below = window.innerHeight - bounds.bottom - gap - inset;
    const maxHeight = menu.querySelector('.dropdown-group') ? 440 : 280;
    const opensAbove = below < Math.min(menu.scrollHeight, maxHeight) && above > below;
    menu.style.width = `${width}px`;
    menu.style.left = `${Math.max(inset, Math.min(bounds.left, window.innerWidth - width - inset))}px`;
    menu.style.maxHeight = `${Math.max(0, Math.min(maxHeight, opensAbove ? above : below))}px`;
    menu.style.top = `${opensAbove ? bounds.top - gap - menu.offsetHeight : bounds.bottom + gap}px`;
  }

  function highlight(index) {
    entries[active]?.node.removeAttribute('data-active');
    active = index;
    const entry = entries[active];
    if (!entry) { trigger.removeAttribute('aria-activedescendant'); return; }
    entry.node.setAttribute('data-active', '');
    trigger.setAttribute('aria-activedescendant', entry.node.id);
    entry.node.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }

  function refresh() {
    const selected = select.selectedOptions[0];
    const name = select.getAttribute('aria-label') || labels.flatMap(label => Array.from(label.childNodes)
      .filter(node => node.nodeType === 3 || node.id === 'project-picker-label').map(node => node.textContent.trim())).filter(Boolean).join(' ') || select.name;
    trigger.setAttribute('aria-label', name);
    menu.setAttribute('aria-label', name);
    trigger.setAttribute('aria-required', String(select.required));
    const description = select.getAttribute('aria-describedby');
    if (description) trigger.setAttribute('aria-describedby', description);
    trigger.disabled = select.matches(':disabled') || !Array.from(select.options).some(enabled);
    renderSelectLabel(text, selected);
    trigger.title = selected?.getAttribute('data-option-detail')?.trim().replace(/^·\s*/, '') ?? '';
    if (select.validity.valid) trigger.removeAttribute('aria-invalid');
    if (!isOpen()) return;
    if (trigger.disabled) { menu.hidePopover(); return; }
    const previous = entries[active]?.option;
    entries = [...select.options].filter(option => !option.hidden).map(option => {
      const node = el('div', '', 'dropdown-choice');
      renderSelectLabel(node, option);
      node.id = `${menu.id}-${option.index}`;
      node.setAttribute('role', 'option');
      node.setAttribute('aria-selected', String(option.selected));
      if (!enabled(option)) node.setAttribute('aria-disabled', 'true');
      // Inside a label, the default click would activate the trigger again.
      node.addEventListener('click', event => { event.preventDefault(); commit(option); });
      return { option, node };
    });
    const content = document.createDocumentFragment();
    let parent, section;
    for (const { option, node } of entries) {
      const group = option.closest('optgroup');
      if (group && group !== parent) {
        section = el('div', '', 'dropdown-group');
        section.setAttribute('role', 'group');
        section.setAttribute('aria-label', group.label);
        section.append(el('div', group.label, 'dropdown-group-label'));
        content.append(section);
      }
      (group ? section : content).append(node);
      parent = group;
    }
    menu.replaceChildren(content);
    const available = option => option && enabled(option);
    const target = available(previous) && entries.some(entry => entry.option === previous) ? previous
      : available(selected) ? selected : entries.find(entry => available(entry.option))?.option;
    position();
    if (isOpen()) highlight(entries.findIndex(entry => entry.option === target));
  }

  function commit(option) {
    if (!option || !enabled(option) || trigger.disabled) return;
    const changed = select.selectedIndex !== option.index;
    select.selectedIndex = option.index;
    menu.hidePopover();
    trigger.focus();
    refresh();
    if (changed) {
      select.dispatchEvent(new Event('input', { bubbles: true }));
      select.dispatchEvent(new Event('change', { bubbles: true }));
    }
  }

  function open() {
    search = '';
    entries = [];
    active = -1;
    menu.showPopover();
    refresh();
  }

  trigger.addEventListener('click', () => { if (isOpen()) menu.hidePopover(); else open(); });
  trigger.addEventListener('keydown', event => {
    const { key } = event;
    const wasOpen = isOpen();
    if (wasOpen && key === 'Tab') { menu.hidePopover(); return; }
    if (wasOpen && key === 'Escape') {
      event.preventDefault(); event.stopPropagation(); menu.hidePopover(); return;
    }
    if (wasOpen && (key === 'Enter' || key === ' ')) {
      event.preventDefault(); commit(entries[active]?.option); return;
    }
    if (['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(key)) {
      event.preventDefault();
      if (!wasOpen) open();
      const choices = entries.flatMap(({ option }, index) => enabled(option) ? [index] : []);
      const offset = choices.indexOf(active);
      if (key === 'Home') highlight(choices[0] ?? -1);
      else if (key === 'End') highlight(choices.at(-1) ?? -1);
      else if (wasOpen) highlight(choices[Math.max(0, Math.min(choices.length - 1, offset + (key === 'ArrowDown' ? 1 : -1)))] ?? -1);
      return;
    }
    if (key.length !== 1 || key === ' ' || event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return;
    event.preventDefault();
    if (!wasOpen) open();
    const time = Date.now();
    search = (time - lastKey < 650 ? search : '') + key.toLocaleLowerCase();
    lastKey = time;
    const index = entries.findIndex(({ option }) => enabled(option) && option.label.toLocaleLowerCase().startsWith(search));
    if (index >= 0) highlight(index);
  });
  menu.addEventListener('mousedown', event => event.preventDefault());
  menu.addEventListener('toggle', () => {
    const open = isOpen();
    trigger.setAttribute('aria-expanded', String(open));
    if (open) {
      window.addEventListener('resize', position);
      window.addEventListener('scroll', position, true);
    } else {
      trigger.removeAttribute('aria-activedescendant');
      window.removeEventListener('resize', position);
      window.removeEventListener('scroll', position, true);
    }
  });
  select.addEventListener('input', refresh);
  select.addEventListener('change', refresh);
  select.addEventListener('invalid', event => {
    event.preventDefault(); trigger.setAttribute('aria-invalid', 'true'); trigger.focus();
  });
  select.form?.addEventListener('reset', () => queueMicrotask(refresh));
  new MutationObserver(refresh).observe(select, { childList: true, subtree: true, characterData: true, attributes: true });
  selectMenus.set(select, { refresh, trigger });
  refresh();
}

export function statusLabel(value) {
  return ({ deferred: t("等待入队"), local_only: t("仅本地保留"), skipped: t("已处理"), blocked: t("上传受阻"), accepted: t("已接收"), 'processing-failed': t("云端处理失败"), prepared: t("已准备上下文"), returned: t("已返回检索结果"), pending: t("等待上传"), expired: t("已过期"), waiting_space: t("等待空间"), creating: t("创建空间中"), uploading: t("上传中"), received: t("已接收"), uploaded: t("已接收"), running: t("云端处理中"), processing: t("云端处理中"), completed: t("已完成"), failed: t("失败"), stopped: t("已停止重试"), installed: t("已安装"), unavailable: t("不可用"), FOUND: t("检索命中"), EMPTY: t("无匹配结果"), UNAVAILABLE: t("记忆暂不可用"), injected: t("已交付上下文"), CONTEXT_MISSING: t("当前轮标识无效") })[value] ?? value ?? '—';
}
export function filterSessions(sessions, filter, batches) {
  return sessions.filter((session) => {
    const day = String(sessionStartedAt(session) ?? '').slice(0, 10);
    return (!filter.agent || session.agentType === filter.agent)
      && (!filter.directory || String(session.cwd ?? '').includes(filter.directory))
      && (!(filter.from || filter.to) || !!day)
      && (!filter.from || day >= filter.from) && (!filter.to || day <= filter.to)
      && (!filter.status || batches.some((batch) => batch.sessionId === session.id && batch.status === filter.status));
  });
}

export function sessionStartedAt(session) {
  return Object.hasOwn(session, 'sourceStartedAt') ? session.sourceStartedAt : session.createdAt;
}
export function sessionUpdatedAt(session) {
  return session.updatedAt ?? session.lastActivityAt ?? sessionStartedAt(session);
}
export function traceChatTime(trace) {
  const time = trace.message?.chat_time;
  return typeof time === 'string' && Number.isFinite(Date.parse(time)) ? time : undefined;
}
function compareTime(a, b) {
  if (!a) return b ? 1 : 0;
  if (!b) return -1;
  const left = Date.parse(a), right = Date.parse(b);
  return Number.isFinite(left) && Number.isFinite(right) ? left - right : String(a).localeCompare(String(b));
}
export function workingDirectoryName(root) {
  if (!root) return '';
  return root.split(root.startsWith('/') ? '/' : /[\\/]/).filter(Boolean).at(-1) || root;
}
export function projectSessionGroups(state) {
  const groups = (state.projects ?? []).map(project => ({ ...project, sessions: [] }));
  const byId = new Map(groups.map(group => [group.id, group]));
  const byDirectory = new Map();
  const tasks = new Map((state.tasks ?? []).map(task => [task.id, task]));
  const unassigned = { id: null, name: t("未归属项目"), root: '', sessions: [] };
  for (const session of state.sessions ?? []) {
    if (['subagent', 'background', 'unknown'].includes(session.sourceKind)) continue;
    const projectId = Object.hasOwn(session, 'projectId') ? session.projectId : tasks.get(session.taskId)?.projectId;
    let group = byId.get(projectId);
    const root = session.cwd;
    // Local directory identity is available before Space binding. These IDs are
    // display filters only; never rewrite the persisted task or upload scope.
    if (!group && !projectId && typeof root === 'string' && /^(\/|[A-Za-z]:[\\/]|\\\\)/.test(root)) {
      group = byDirectory.get(root);
      if (!group) {
        const name = workingDirectoryName(root);
        group = { id: `local-directory:${root}`, name, root, sessions: [] };
        byDirectory.set(root, group);
        groups.push(group);
      }
    }
    (group ?? unassigned).sessions.push(session);
  }
  for (const group of [...groups, unassigned]) {
    group.sessions.sort((a, b) => compareTime(sessionStartedAt(a), sessionStartedAt(b)) || String(a.id).localeCompare(String(b.id)));
    group.firstActivityAt = group.firstActivityAt ?? sessionStartedAt(group.sessions[0] ?? {});
    group.turnCount = group.sessions.reduce((total, session) => total + (Number(session.turnCount) || 0), 0);
  }
  groups.sort((a, b) => compareTime(a.firstActivityAt, b.firstActivityAt) || String(a.id).localeCompare(String(b.id)));
  return [...groups, unassigned];
}
export function sessionTitle(session) {
  if (typeof session.title === 'string' && session.title.trim()) return session.title;
  const id = String(session.nativeSessionId || session.id || '');
  return t("未命名会话 · {0}", (id.startsWith('session-') ? id.slice(8) : id).slice(0, 8));
}
export function agentDisplayName(id, name) {
  return id === 'codex-cli' ? 'ChatGPT' : name ?? id;
}

export function directoryWarning(issue) {
  return {
    'directory-changed': t("原路径已被其他目录占用，请核对原绑定。"),
    'directory-unavailable': t("原工作目录不可用，请检查位置和访问权限。"),
    'directory-conflict': t("目录对应多个项目，请核对归属后再绑定。"),
  }[issue];
}

export function projectBindingTable(projects, agents, openSpaces) {
  const table = el('table', '', 'binding-table'), head = el('thead'), heading = el('tr'), body = el('tbody');
  const directoryLabel = t("工作目录");
  for (const title of ['Agent', directoryLabel, t("已绑定 Space")]) { const cell = el('th', title); attr(cell, 'scope', 'col'); heading.append(cell); }
  head.append(heading);
  const names = new Map(agents.map(agent => [agent.agentId, agent.name]));
  for (const project of projects) {
    const row = el('tr'), agent = el('td'), name = el('td', project.name, 'binding-project-name'), spaces = el('td');
    if (project.root) name.append(el('small', project.root, 'mono binding-project-directory'));
    if (project.bindingUnavailable) name.append(el('small', directoryWarning(project.bindingUnavailable), 'warning'));
    attr(agent, 'data-label', 'Agent'); attr(name, 'data-label', directoryLabel); attr(spaces, 'data-label', t("已绑定 Space"));
    agent.append(el('span', agentDisplayName(project.agentType, names.get(project.agentType)) ?? t("待识别"), 'binding-agent'));
    const count = project.spaceIds?.length ?? 0;
    const open = el('button', count ? t("{0} 个 Space", count) : t("未绑定 Space"), 'text-button action-forward space-list-open');
    open.type = 'button'; attr(open, 'title', t("查看绑定的 Space 名称与 ID")); attr(open, 'data-scope-id', project.id); attr(open, 'aria-label', t("查看 {0} 的 Space 列表", project.name));
    attr(open, 'aria-haspopup', 'dialog');
    open.addEventListener('click', () => openSpaces(project, open)); spaces.append(open);
    row.append(agent, name, spaces); body.append(row);
  }
  table.append(head, body);
  return table;
}

function lineIcon(d) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  attr(svg, 'viewBox', '0 0 24 24'); attr(svg, 'fill', 'none'); attr(svg, 'stroke', 'currentColor');
  attr(svg, 'stroke-width', '1.7'); attr(svg, 'stroke-linecap', 'round'); attr(svg, 'stroke-linejoin', 'round'); attr(svg, 'aria-hidden', 'true');
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  attr(path, 'd', d);
  svg.append(path);
  return svg;
}

function spaceAction(kind, label, callback) {
  const button = el('button', '', `space-icon-button${kind === 'unbind' ? ' danger' : ''}`);
  button.type = 'button'; attr(button, 'title', label); attr(button, 'aria-label', label);
  button.append(lineIcon(kind === 'copy' ? 'M9 9h11v11H9zM15 5V3H3v12h2' : 'M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7M14 10v7'));
  button.addEventListener('click', async () => { button.disabled = true; try { await callback(); } finally { button.disabled = false; } });
  return button;
}

export function spaceBindingItem(space, copy, unbind) {
  const item = el('li', '', 'space-binding-item'), identity = el('div', '', 'space-binding-identity');
  identity.append(el('strong', space.name || t("未命名 Space"), 'space-binding-name'), el('code', space.spaceId, 'mono'));
  const actions = el('div', '', 'space-binding-actions');
  actions.append(
    spaceAction('copy', t("复制 Space ID {0}", space.spaceId), () => copy(space.spaceId)),
    spaceAction('unbind', t("解绑 Space {0}", space.name || space.spaceId), () => unbind(space.spaceId)));
  item.append(identity, actions);
  return item;
}


function imageReference(value, position = 1) {
  if (!value || typeof value !== 'object') return undefined;
  if (!['input_image', 'output_image', 'image', 'image_url', 'local_image', 'image_generation_call', 'image_generation'].includes(value.type)
    && !String(value.mimeType ?? value.mime_type ?? value.media_type ?? '').startsWith('image/')) return undefined;
  const path = typeof value.path === 'string' && !value.path.startsWith('data:') ? value.path : '';
  const name = value.name ?? value.filename ?? (path ? `[Image #${position}]` : '');
  return name || path ? `<image${name ? ` name=${name}` : ''}${path ? ` path=${JSON.stringify(path)}` : ''}>` : '[image]';
}
function traceText(value) {
  if (typeof value === 'string') return value;
  if (value == null) return '';
  if (Array.isArray(value)) return value.map(traceText).join('\n');
  const reference = imageReference(value);
  if (reference !== undefined) return reference;
  if (typeof value.text === 'string') return value.text;
  return JSON.stringify(value, (key, part) => imageReference(part) ?? (['image_url', 'imageUrl', 'b64_json', 'image_base64'].includes(key) ? '[image]' : part), 2);
}
function compactText(text, limit = 80) {
  const compact = String(text).replace(/\s+/g, ' ').trim();
  return compact.length > limit ? `${compact.slice(0, limit)}…` : compact;
}
function toolEntry(tool, result = false) {
  const call = tool.function ?? tool;
  return {
    kind: result ? 'result' : 'call',
    id: tool.tool_call_id ?? tool.tool_use_id ?? tool.toolCallId ?? tool.call_id ?? tool.id,
    name: call.name ?? tool.tool_name ?? tool.toolName,
    input: call.arguments ?? call.input ?? tool.tool_input,
    output: result ? tool.content ?? tool.output ?? tool.result : undefined,
    failed: tool.is_error || tool.isError || tool.success === false || ['failed', 'error'].includes(tool.status),
    succeeded: tool.success === true || tool.status === 'success',
    duration: tool.duration_ms ?? tool.durationMs,
  };
}
const thinkingTypes = ['thinking', 'reasoning', 'reasoning_text', 'reasoning_summary_text', 'redacted_thinking'];
const toolUseTypes = ['tool_use', 'tool-call', 'tool_call', 'toolCall'];
const toolResultTypes = ['tool_result', 'tool-result'];
function thinkingText(value) {
  if (typeof value === 'string') return value;
  if (Array.isArray(value)) {
    const parts = value.map(thinkingText).filter(Boolean);
    return parts.some(part => part && typeof part.render === 'function') ? joinText(parts, '\n') : parts.join('\n');
  }
  if (!value || typeof value !== 'object') return '';
  if (value.type === 'redacted_thinking') return t("宿主未提供可读的思考内容。");
  return thinkingText(value.thinking ?? value.text ?? value.summary ?? value.content);
}
function traceEntries(message) {
  if (!['user', 'assistant', 'tool'].includes(message.role)) return [];
  const parts = Array.isArray(message.content) ? message.content : [message.content];
  if (message.role === 'tool') {
    if (parts.length && parts.every(part => toolResultTypes.includes(part?.type))) {
      return parts.map(part => toolEntry(parts.length === 1 ? { ...message, ...part, content: part.content ?? part.output ?? part.result } : part, true));
    }
    return [toolEntry(message, true)];
  }
  const entries = [], text = [];
  let kind = message.role === 'user' ? 'user' : message.channel === 'analysis' ? 'thinking' : 'answer';
  const flushText = () => {
    if (!text.length) return;
    const content = text.some(value => value && typeof value.render === 'function') ? joinText([...text], '\n') : text.join('\n'); text.length = 0;
    if (!content) return;
    entries.push({ kind, content });
  };
  // Structured blocks are authoritative; use separate reasoning fields only when absent.
  if (message.role === 'assistant' && !parts.some(part => thinkingTypes.includes(part?.type))) {
    const reasoning = thinkingText(message.reasoning_content ?? message.thinking ?? message.reasoning);
    if (reasoning) entries.push({ kind: 'thinking', content: reasoning });
  }
  let imagePosition = 0;
  for (let index = 0; index < parts.length; index++) {
    const part = parts[index];
    const type = part?.type;
    const reference = imageReference(part, imagePosition + 1);
    if (reference !== undefined) {
      imagePosition++;
      const previous = parts[index - 1]?.text;
      const labelled = typeof previous === 'string' && previous.startsWith('<image name=') && previous.endsWith('>') && !previous.includes('\n');
      if (!labelled) text.push(reference);
      if (parts[index + 1]?.text === '</image>') index++;
      continue;
    }
    if (toolUseTypes.includes(type)) { flushText(); entries.push(toolEntry(part)); }
    else if (toolResultTypes.includes(type)) { flushText(); entries.push(toolEntry(part, true)); }
    else {
      const nextKind = message.role === 'user' ? 'user' : thinkingTypes.includes(type) || message.channel === 'analysis' ? 'thinking' : 'answer';
      if (kind !== nextKind) flushText();
      kind = nextKind;
      text.push(kind === 'thinking' ? thinkingText(part) : traceText(part));
    }
  }
  flushText();
  for (const call of message.tool_calls ?? []) entries.push(toolEntry(call));
  return entries;
}

/** Agent is the outer scope; retain explicit project IDs, including null for unassigned. */
export function traceScopeGroups(state, agent = '') {
  return projectSessionGroups(state).map(group => {
    const sessions = group.sessions.filter(session => !agent || session.agentType === agent);
    const scope = agent && state.bindings?.find(binding => binding.agentType === agent && binding.projectId === group.id);
    return { ...group, name: scope?.name ?? group.name, sessions, turnCount: sessions.reduce((sum, session) => sum + (Number(session.turnCount) || 0), 0) };
  }).filter(group => group.sessions.length);
}
export function traceScopeSessions(groups, { project = undefined, query = '', from = '', to = '' } = {}) {
  const sessions = groups.filter(group => project === undefined || group.id === project).flatMap(group => group.sessions);
  const needle = query.trim().toLocaleLowerCase();
  return filterSessions(sessions, { from, to }, []).filter(session => !needle ||
    [session.title, session.id, session.nativeSessionId].some(value => String(value ?? '').toLocaleLowerCase().includes(needle)))
    .sort((a, b) => {
      const left = sessionUpdatedAt(a), right = sessionUpdatedAt(b);
      if (!left) return right ? 1 : String(a.id).localeCompare(String(b.id));
      if (!right) return -1;
      return compareTime(right, left) || String(a.id).localeCompare(String(b.id));
    });
}

const traceIcons = {
  user: 'M16 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4 21v-2a6 6 0 0 1 6-5h4a6 6 0 0 1 6 5v2',
  answer: 'M12 3v4m-2-4h4M6 7h12q3 0 3 3v7q0 3-3 3H6q-3 0-3-3v-7q0-3 3-3M8.5 12v3m7-3v3M1 12v3m22-3v3',
  thinking: 'M9 18h6M10 21h4M9 15c0-2-4-3-4-7a7 7 0 0 1 14 0c0 4-4 5-4 7M12 5a3 3 0 0 1 3 3',
  tools: 'M15 4a6 6 0 0 0-7 7L2.9 16.1a3.5 3.5 0 0 0 5 5L13 16a6.5 6.5 0 0 0 7.5-8L16 12l-4-4 4-4Z',
  fold: 'M5 3l7 6 7-6M5 21l7-6 7 6',
};

function traceClock(time) {
  if (!time || !Number.isFinite(Date.parse(time))) return el('time', t("原始时间缺失"));
  const clock = el('time', dateText(time, true));
  attr(clock, 'datetime', time);
  attr(clock, 'title', dateText(time));
  return clock;
}

// Only unique, ordered pairs in the same turn and agent can share a call number.
// Interleaved results keep their own slot so nothing jumps over another event.
function turnEvents(traces) {
  const events = [], pairs = new Map();
  let number = 0;
  for (const trace of traces) {
    const agent = trace.agentPath || trace.message?.agent_path;
    const scope = JSON.stringify([trace.originSessionId ?? trace.sessionId ?? '', agent ?? '']);
    for (const entry of traceEntries(trace.message ?? {})) {
      const event = { ...entry, agent, scope, time: traceChatTime(trace), index: events.length };
      events.push(event);
      if (entry.kind === 'call') event.number = ++number;
      if (!entry.id) continue;
      const key = JSON.stringify([scope, entry.id]);
      if (!pairs.has(key)) pairs.set(key, []);
      pairs.get(key).push(event);
    }
  }
  for (const pair of pairs.values()) {
    const [call, result] = pair;
    if (pair.length !== 2 || call.kind !== 'call' || result.kind !== 'result') continue;
    call.result = result;
    result.number = call.number;
    result.name ??= call.name;
    result.inline = result.index === call.index + 1;
  }
  return events.filter(event => !event.inline);
}

function payload(label, value) {
  const detail = el('details', '', 'trace-payload'), summary = el('summary');
  const text = traceText(value);
  summary.append(el('span', label), el('code', compactText(text), 'trace-preview'));
  detail.append(summary, el('pre', text));
  return detail;
}

function toolCard(event) {
  const card = el('details', '', 'trace-tool'), heading = el('summary');
  const result = event.kind === 'result' ? event : event.result;
  const failed = result?.failed || event.failed;
  const status = failed ? t("执行出错") : result?.succeeded || event.succeeded ? t("成功") : result ? t("已返回结果") : t("暂无结果");
  if (event.number) heading.append(el('span', '#' + event.number, 'trace-index'));
  if (event.kind === 'result') heading.append(el('span', t("工具结果")));
  if (event.name || event.kind === 'call') heading.append(el('code', event.name || t("工具调用"), 'trace-name'));
  heading.append(el('span', status, failed ? 'trace-outcome error' : 'trace-outcome'));
  const duration = result?.duration ?? event.duration;
  const interval = Date.parse(result?.time) - Date.parse(event.time);
  if (Number.isFinite(duration) && duration >= 0) heading.append(el('span', t("耗时 {0} ms", duration), 'trace-duration'));
  else if (event.kind === 'call' && interval >= 0) heading.append(el('span', t("返回间隔 {0} ms", interval), 'trace-duration'));
  card.append(heading);
  const meta = el('div', '', 'trace-tool-meta');
  if (event.id) meta.append(el('span', t("调用标识：{0}", event.id)));
  meta.append(traceClock(event.time));
  if (result?.inline) meta.append(el('span', t("结果时间：{0}", result.time ? dateText(result.time) : t("原始时间缺失"))));
  card.append(meta);
  const input = event.input ?? (result?.inline ? result.input : undefined);
  if (input !== undefined) card.append(payload(t("输入"), input));
  if (event.kind === 'result' || result?.inline) {
    let output = result.output;
    if (typeof output === 'string') {
      try { output = JSON.parse(output) ?? output; } catch { /* Plain tool text. */ }
    }
    card.append(payload(result.failed ? t("错误结果") : t("输出"), output));
  }
  return card;
}

function renderSteps(target, events, controls) {
  const execution = [];
  const labels = { user: t("用户"), thinking: t("思考摘要"), answer: t("助手"), tools: t("工具调用") };
  for (let i = 0; i < events.length; i++) {
    const event = events[i];
    const kind = event.kind === 'call' || event.kind === 'result' ? 'tools' : event.kind;
    const block = el(kind === 'thinking' ? 'details' : 'section', '', 'trace-block trace-' + kind);
    const label = el(kind === 'thinking' ? 'summary' : 'div', '', 'trace-role');
    label.append(lineIcon(traceIcons[kind]), el('span', labels[kind]));
    if (event.agent) label.append(el('span', event.agent, 'trace-agent'));
    block.append(label);
    if (kind === 'tools') {
      let calls = 0;
      do {
        if (events[i].kind === 'call') calls++;
        block.append(toolCard(events[i]));
        const next = events[i + 1];
        if (next?.scope !== event.scope || !['call', 'result'].includes(next.kind)) break;
        i++;
      } while (true);
      if (calls) label.append(el('span', t("{0} 次", calls), 'trace-count'));
    } else {
      if (kind === 'thinking') label.append(el('span', typeof event.content === 'string' ? compactText(event.content) : event.content, 'trace-preview'));
      block.append(el('pre', event.content, 'trace-body'));
    }
    label.append(traceClock(event.time));
    if (kind === 'thinking' || kind === 'tools') execution.push(block);
    target.append(block);
  }
  if (!execution.length) return;
  const toggle = el('button', '', 'trace-execution-toggle'), label = el('span');
  toggle.type = 'button';
  toggle.append(lineIcon(traceIcons.fold), label);
  const show = visible => {
    for (const block of execution) block.hidden = !visible;
    attr(toggle, 'aria-expanded', visible);
    setText(label, visible ? t("收起执行过程") : t("展开执行过程"));
  };
  show(true);
  toggle.addEventListener('click', () => show(execution[0].hidden));
  controls.append(toggle);
}

export function taskTurnInline(group, number, startedAt, expanded = true) {
  const article = el('article', '', 'trace-turn'), header = el('div', '', 'trace-turn-heading');
  const toggle = el('button', '', 'trace-toggle'), steps = el('div', '', 'trace-steps');
  toggle.type = 'button';
  toggle.append(el('strong', t("第 {0} 轮", number)));
  const traces = group.traces ?? [];
  for (const trace of traces) {
    if (trace.message?.role !== 'user') continue;
    const question = traceEntries(trace.message).find(entry => entry.kind === 'user');
    if (!question) continue;
    toggle.append(el('span', compactText(question.content), 'trace-preview'));
    break;
  }
  const executionStates = { running: t("执行中"), completed: t("执行结束"), failed: t("执行失败"), cancelled: t("已取消"), interrupted: t("已中断") };
  const captureStates = { catching_up: t("历史回填中"), collecting: t("采集中"), awaiting_children: t("等待子任务"), complete: t("采集完整"), incomplete: t("采集有缺口") };
  const states = [executionStates[group.executionStatus], captureStates[group.captureStatus],
    group.uploadStatus && statusLabel(group.uploadStatus), group.missingTime && t("缺少原始时间"),
    group.bindingOperation && t("空间绑定操作（已脱敏）")].filter(Boolean);
  const status = el('span', joinText(states), 'turn-status');
  if (states.length) toggle.append(status);
  toggle.append(traceClock(startedAt));
  header.append(toggle);
  article.append(header, steps);
  const show = open => {
    if (open && !steps.children.length) renderSteps(steps, turnEvents(traces), header);
    steps.hidden = !open;
    status.hidden = !open && group.captureStatus !== 'incomplete';
    attr(toggle, 'aria-expanded', open);
  };
  show(expanded);
  toggle.addEventListener('click', () => show(steps.hidden));
  return article;
}
