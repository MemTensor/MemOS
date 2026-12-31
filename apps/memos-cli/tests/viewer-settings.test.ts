import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';

// viewer-cloud-config
{
  class Element {
    max = ''; placeholder = ''; value = ''; type = 'password'; textContent = ''; hidden = false; disabled = false; required = false; checked = false; className = ''; name = '';
    children: Element[] = []; elements: Record<string, Element> = {}; listeners: Record<string, (event?: any) => any> = {}; dataset = {};
    append(...nodes: Element[]) { this.children.push(...nodes); }
    replaceChildren(...nodes: Element[]) { this.children = nodes; }
    addEventListener(type: string, callback: (event?: any) => any) { this.listeners[type] = callback; }
    open = false; returnValue = ''; focused = false;
    focus() { this.focused = true; }
    showModal() { this.open = true; }
    close(value = '') { this.open = false; this.returnValue = value; this.listeners.close?.(); }
    setAttribute() {} querySelector() { return this.elements.submit; }
    get text(): string { return this.textContent + this.children.map(node => node.text).join(''); }
  }
  async function harness(uploadUserId = 'memos-cli') {
    const nodes = new Map<string, Element>();
    const node = (id: string) => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id)!; };
    const form = node('#config-form');
    for (const name of ['baseUrl', 'apiKey', 'uploadUserId', 'historyLookbackCount', 'historyLookbackUnit', 'historyTurnLimit', 'submit']) {
      const field = new Element(); field.name = name; form.elements[name] = field;
    }
    const document = { querySelector: node, querySelectorAll: () => [], createElement: () => new Element(), addEventListener() {} };
    (globalThis as any).document = document;
    // @ts-expect-error Viewer is plain browser JavaScript.
    const view = await import('../viewer/view.js');
    let savedKey = 'abcdefghijkl';
    const settings = { authMode: 'token', baseUrl: 'https://memos.example.invalid/api/openmem/v1', userId: 'user', uploadUserId, uploadMaxTokens: 39000, historyLookback: { count: 7, unit: 'days' }, historyTurnLimit: 1000, historyLimits: { days: 92, months: 3, turns: 50000 }, connectionConfigured: true, keyConfigured: true, apiKeyLength: 12 };
    let revealKey = async () => ({ apiKey: savedKey });
    const requests: { path: string; options: any }[] = [];
    const source = (await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8')).replace(/^import .*?;\n/gm, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
    const context: any = { ...view, document, setTimeout, clearTimeout, window: { location: { hash: '' }, addEventListener() {} }, fetch: async (path: string, options: any) => {
      requests.push({ path, options });
      if (path === '/api/config/reveal-key') return { ok: true, json: revealKey };
      if (!options.body) return { ok: true, json: async () => ({ ...settings }) };
      const body = JSON.parse(options.body);
      if (body.apiKey !== undefined) savedKey = body.apiKey;
      if (body.baseUrl && new URL(body.baseUrl).pathname === '/') body.baseUrl = body.baseUrl.replace(/\/+$/, '') + '/api/openmem/v1';
      Object.assign(settings, body, { apiKey: undefined, apiKeyLength: savedKey.length, keyConfigured: !!savedKey });
      return { ok: true, json: async () => ({ ...settings }) };
    } };
    runInNewContext(source + `\nreload = async () => true; globalThis.app = { setConfig(next) { config = next; }, setReload(fn) { reload = fn; }, renderSettings, toggleUpload };`, context);
    context.app.setConfig({ ...settings });
    return { app: context.app, form, requests, node, settings, window: context.window, clear: node('#clear-api-key'), toggle: node('#toggle-api-key'),
      dialog: node('#settings-dialog'), notice: node('#config-notice'), setReveal(fn: typeof revealKey) { revealKey = fn; } };
  }

  test('settings toggle an entered replacement without fetching or losing the draft', async () => {
    const h = await harness(); h.app.renderSettings();
    const field = h.form.elements.apiKey!; field.value = 'replacement';
    h.form.listeners.input!({ target: field });
    await h.toggle.listeners.click!();
    assert.equal(field.type, 'text'); assert.equal(h.requests.length, 0);
    await h.toggle.listeners.click!();
    assert.equal(field.type, 'password'); assert.equal(field.value, 'replacement');
    await h.form.listeners.submit!({ preventDefault() {}, currentTarget: h.form });
    assert.equal(JSON.parse(h.requests[0]!.options.body).apiKey, 'replacement');
  });

  test('settings show the full API URL and save a replacement without replacing the saved Key', async () => {
    const h = await harness(); h.app.renderSettings();
    assert.equal(h.form.elements.baseUrl!.value, 'https://memos.example.invalid/api/openmem/v1');
    h.form.elements.baseUrl!.value = ' https://another.invalid ';
    await h.form.listeners.submit!({ preventDefault() {}, currentTarget: h.form });
    const request = h.requests[0]!;
    assert.equal(request.path, '/api/config');
    assert.equal(request.options.method, 'PUT');
    const body = JSON.parse(request.options.body);
    assert.equal(body.baseUrl, 'https://another.invalid');
    assert.equal(Object.hasOwn(body, 'apiKey'), false);
    assert.equal(h.form.elements.baseUrl!.value, 'https://another.invalid/api/openmem/v1');
    assert.match(h.notice.text, /设置已保存/);
  });

  test('settings allow clearing the service URL without clearing the saved API key', async () => {
    const html = await readFile(new URL('../viewer/index.html', import.meta.url), 'utf8');
    const field = html.match(/<input[^>]*name="baseUrl"[^>]*>/)?.[0];
    assert.ok(field && !/\brequired\b|\bvalue=/.test(field));
    const h = await harness(); h.app.renderSettings();
    h.form.elements.baseUrl!.value = '';
    await h.form.listeners.submit!({ preventDefault() {}, currentTarget: h.form });
    const body = JSON.parse(h.requests[0]!.options.body);
    assert.equal(body.baseUrl, '');
    assert.equal(Object.hasOwn(body, 'apiKey'), false);
    assert.equal(h.form.elements.baseUrl!.value, '');
    assert.equal(h.form.elements.apiKey!.placeholder, '*****');
  });

  test('opening settings reads the current server URL even with cached settings', async () => {
    const h = await harness();
    const trigger = h.node('#open-settings');
    for (const url of ['', 'https://changed.invalid/custom']) {
      h.settings.baseUrl = url;
      await trigger.listeners.click!({ currentTarget: trigger });
      assert.equal(h.form.elements.baseUrl!.value, url);
    }
    assert.deepEqual(h.requests.map(r => r.path), ['/api/config', '/api/config']);
  });

  test('a saved configuration stays saved if the following read fails', async () => {
    for (const refresh of [async () => false, async () => { throw new Error('offline'); }]) {
      const h = await harness();
      h.app.renderSettings();
      h.app.setReload(refresh);
      h.form.elements.uploadUserId!.value = 'corrected';
      const saving = h.form.listeners.submit!({ preventDefault() {}, currentTarget: h.form });
      h.node('#user-id-dialog').close('confirm');
      await saving;
      assert.equal(h.requests.length, 1);
      assert.match(h.notice.text, /设置已保存.*刷新失败/);
      assert.doesNotMatch(h.notice.text, /保存失败/);
      assert.equal(h.form.elements.uploadUserId!.value, 'corrected');
    }
  });

  test('automatic upload waits for a configured cloud connection', async () => {
    const h = await harness();
    h.window.location.hash = '#overview';
    h.settings.baseUrl = '';
    h.settings.connectionConfigured = false;
    await h.app.toggleUpload();
    await h.app.toggleUpload();
    assert.equal(h.node('#upload-status').text, '待配置云连接');
  });

  test('upload control uses the write receipt without rereading the whole Viewer', async () => {
    const h = await harness();
    h.window.location.hash = '#overview';
    let reloads = 0;
    h.app.setReload(async () => { reloads++; });
    await h.app.toggleUpload();
    assert.equal(h.node('#upload-status').text, '已暂停');
    assert.equal(h.node('#pause-overview').text, '恢复上传');
    await h.app.toggleUpload();
    assert.equal(h.node('#upload-status').text, '自动上传中');
    assert.equal(h.requests.length, 2);
    assert.equal(reloads, 0);
  });

  test('saving unchanged settings hides the revealed Key without resubmitting credentials', async () => {
    const h = await harness(); h.app.renderSettings();
    await h.toggle.listeners.click!();
    const key = h.form.elements.apiKey!;
    assert.equal(key.type, 'text');
    assert.ok(key.value);
    await h.form.listeners.submit!({ preventDefault() {}, currentTarget: h.form });
    assert.equal(key.type, 'password');
    assert.equal(key.value, '');
    assert.equal(h.requests.at(-1)!.options.method, 'PUT');
    assert.deepEqual(JSON.parse(h.requests.at(-1)!.options.body), {
      uploadUserId: 'memos-cli', historyLookback: { count: 7, unit: 'days' }, historyTurnLimit: 1000,
    });
  });

  test('settings load and save the project upload username', async () => {
    const h = await harness('Alice-01'); h.app.renderSettings();
    const field = h.form.elements.uploadUserId!;
    assert.equal(field.value, 'Alice-01');
    field.value = 'Bob_02';
    const submit = () => h.form.listeners.submit!({ preventDefault() {}, currentTarget: h.form });
    const cancel = submit();
    const dialog = h.node('#user-id-dialog');
    assert.equal(dialog.open, true);
    assert.equal(h.node('#user-id-current').text, 'Alice-01');
    assert.equal(h.node('#user-id-next').text, 'Bob_02');
    assert.equal(h.requests.length, 0);
    dialog.close('cancel');
    await cancel;
    assert.equal(h.requests.length, 0);
    assert.equal(field.focused, true);
    assert.equal(field.value, 'Bob_02');
    const saving = submit();
    dialog.close('confirm');
    await saving;
    assert.equal(h.requests.length, 1);
    assert.equal(JSON.parse(h.requests[0]!.options.body).uploadUserId, 'Bob_02');
    assert.equal(field.value, 'Bob_02');
    assert.match(h.notice.text, /设置已保存/);
  });

  test('the upload username field enforces the allowed characters and length', async () => {
    const html = await readFile(new URL('../viewer/index.html', import.meta.url), 'utf8');
    const field = html.match(/<input[^>]*name="uploadUserId"[^>]*>/)?.[0];
    assert.ok(field && /\brequired\b/.test(field));
    const pattern = field.match(/pattern="([^"]+)"/)?.[1];
    assert.ok(pattern);
    const valid = new RegExp('^(?:' + pattern + ')$', 'v');
    for (const value of ['a', 'memos-cli', 'X_0123456789-1234567']) assert.ok(valid.test(value));
    for (const value of [' a', 'a b', 'a.b', '用户', 'a'.repeat(21)]) assert.ok(!valid.test(value));
  });

  test('settings discard a revealed Key on close and ignore a reveal response after clearing', async () => {
    const h = await harness(); h.app.renderSettings();
    await h.toggle.listeners.click!(); h.dialog.listeners.close!();
    const field = h.form.elements.apiKey!;
    assert.equal(field.type, 'password'); assert.equal(field.value, '');
    let finish!: (value: { apiKey: string }) => void;
    let started!: () => void;
    const reading = new Promise<void>(resolve => { started = resolve; });
    h.setReveal(() => new Promise(resolve => { finish = resolve; started(); }));
    const pending = h.toggle.listeners.click!();
    await reading;
    h.clear.listeners.click!(); finish({ apiKey: 'old-saved-key' }); await pending;
    assert.equal(field.value, ''); assert.equal(field.type, 'password');
    assert.equal(field.placeholder, '');
  });

  test('settings edit the history window and turn cap, using the bounds returned by the server', async () => {
    const h = await harness();
    h.app.renderSettings();
    const fields = h.form.elements;
    assert.equal(fields.historyLookbackUnit!.value, 'days');
    assert.equal(Number(fields.historyLookbackCount!.max), 92);
    fields.historyLookbackUnit!.value = 'months';
    h.form.listeners.change!({ target: fields.historyLookbackUnit });
    assert.equal(Number(fields.historyLookbackCount!.max), 3);
    assert.equal(Number(fields.historyTurnLimit!.max), 50000);
    fields.historyLookbackCount!.value = '2';
    fields.historyTurnLimit!.value = '2400';
    await h.form.listeners.submit!({ preventDefault() {}, currentTarget: h.form });
    assert.deepEqual(JSON.parse(h.requests.at(-1)!.options.body), {
      uploadUserId: 'memos-cli', historyLookback: { count: 2, unit: 'months' }, historyTurnLimit: 2400,
    });
  });
}

test('Viewer retires history controls, confirmation settings and dedicated binding polling', async () => {
  const html = await readFile(new URL('../viewer/index.html', import.meta.url), 'utf8');
  const app = await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8');
  assert.doesNotMatch(html, /name="userId"|用户标识|automatic-history-settings-hint|updated-at/);
  assert.doesNotMatch(app, /elements\.userId|automatic-history-settings-hint|updated-at|新绑定的 Space 会自动上传/);
  assert.match(html, /name="apiKey"[\s\S]*name="uploadUserId"[\s\S]*<h3>自动历史上传/);
  assert.equal(/history-upload-dialog|historyUploadConfirmCount/.test(html), false);
  assert.equal(/changeHistory|confirmHistoryUpload|pollProjects|projectPoll|historyUploadConfirmCount/.test(app), false);
});

test('the upload username and history settings switch between Chinese and English', async () => {
  const html = await readFile(new URL('../viewer/index.html', import.meta.url), 'utf8');
  const title = html.match(/<h3>([^<]+)<\/h3>\s*<div class="inline-form">\s*<label[^>]*>时间范围/)?.[1];
  assert.ok(title, 'automatic history settings heading exists');
  const label = html.match(/<label for="settings-upload-user-id">([^<]+)/)?.[1]?.trim();
  const help = html.match(/<small id="upload-user-id-help">([^<]+)/)?.[1];
  assert.ok(label && help);
  const nodes = [title, label, help].map(data => ({ nodeType: 3, data }));
  const root = { tagName: 'DIV', childNodes: nodes, getAttribute: () => null, querySelectorAll: () => [] };
  // @ts-expect-error Viewer translations are intentionally plain browser JavaScript.
  const { getLanguage, initTranslations, setLanguage } = await import('../viewer/i18n.js');
  const previous = getLanguage();
  try {
    setLanguage('zh', root);
    initTranslations(root);
    setLanguage('en', root);
    assert.equal(nodes[0]!.data, 'Automatic History Upload');
    assert.equal(nodes[1]!.data, 'Cloud username');
    assert.match(nodes[2]!.data, /personal and project memory.*new username/i);
    setLanguage('zh', root);
    assert.deepEqual(nodes.map(node => node.data), ['自动历史上传', '云端用户名', help]);
  } finally { setLanguage(previous, root); }
});

// viewer-hook-authorization
{
  class Element {
    children: Element[] = []; textContent = ''; hidden = false; disabled = false; className = ''; elements = {}; dataset = {};
    listeners: Record<string, (event?: any) => any> = {};
    append(...nodes: Element[]) { this.children.push(...nodes); }
    replaceChildren(...nodes: Element[]) { this.children = nodes; }
    addEventListener(type: string, callback: (event?: any) => any) { this.listeners[type] = callback; }
    setAttribute() {}
    get text(): string { return this.textContent + this.children.map(node => node.text).join(''); }
  }
  const all = (node: Element): Element[] => [node, ...node.children.flatMap(all)];
  test('Viewer keeps a configured Desktop plugin pending until the host confirms activation', async () => {
    const nodes = new Map<string, Element>();
    const node = (id: string) => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id)!; };
    const document = { querySelector: node, querySelectorAll: () => [], createElement: () => new Element(), addEventListener() {} };
    (globalThis as any).document = document;
    // @ts-expect-error Viewer is browser JavaScript.
    const view = await import('../viewer/view.js');
    const source = (await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8'))
      .replace(/^import .*?;\n/gm, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
    const context: any = { ...view, document, window: { location: { hash: '#agents' }, addEventListener() {} } };
    runInNewContext(source + '\nglobalThis.app = { renderAgents, agentActionMessage };', context);
    const agent = { id: 'claude-cowork', name: 'Claude Cowork', installed: false, pluginEnabled: false };
    const render = () => context.app.renderAgents({ available: [agent] });
    await render();
    assert.match(node('#agent-list').text, /未接入/);
    agent.installed = true;
    await render();
    assert.match(node('#agent-list').text, /已配置，待启用.*Claude Cowork.*当前账号.*更新接入配置.*停止接入/s);
    assert.doesNotMatch(node('#agent-list').text, /已接入/);
    assert.match(String(context.app.agentActionMessage(agent, 'install')), /当前账号/);
    assert.doesNotMatch(String(context.app.agentActionMessage(agent, 'uninstall')), /当前账号/);
    agent.pluginEnabled = true;
    await render();
    assert.match(node('#agent-list').text, /已接入/);
    assert.doesNotMatch(node('#agent-list').text, /待启用/);
  });
  test('Viewer keeps Codex pending until recheck confirms trust and never treats a failed check as active', async () => {
    const nodes = new Map<string, Element>();
    const node = (id: string) => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id)!; };
    const document = { querySelector: node, querySelectorAll: () => [], createElement: () => new Element(), addEventListener() {} };
    (globalThis as any).document = document;
    // @ts-expect-error Viewer is browser JavaScript.
    const view = await import('../viewer/view.js');
    let status = 'pending', unavailable = false;
    let issues = [{ eventName: 'PreCompact', reason: 'untrusted' }];
    let host: string | undefined = 'chatgpt';
    const requests: string[] = [];
    const source = (await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8'))
      .replace(/^import .*?;\n/gm, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
    const context: any = { ...view, document, window: { location: { hash: '#agents' }, addEventListener() {} },
      fetch: async (path: string) => {
        requests.push(path);
        if (unavailable && path.endsWith('/authorization')) throw new Error('offline');
        return { ok: true, json: async () => path === '/api/adapters?defaultsOnly=1'
          ? [{ id: 'codex-cli', name: 'Codex CLI', version: host ? 'codex-cli 0.177.4' : null,
            detected: !!host, codexHost: host, versions: ['0.149.0'], support: host ? 'unverified' : 'not-detected',
            installed: true, limitations: ['Hook trust'] }]
          : path.endsWith('/authorization') ? { status, issues } : { installed: true, authorization: { status, issues } } };
      } };
    runInNewContext(source + '\nreload = renderAgents; globalThis.app = { renderAgents, changeAdapter };', context);
    await context.app.renderAgents();
    assert.match(node('#agent-list').text, /待授权/);
    assert.match(node('#agent-list').text, /ChatGPT.*0\.177\.4/s);
    assert.doesNotMatch(node('#agent-list').text, /Codex CLI|codex-cli 0\./);
    assert.match(node('#agent-list').text, /ChatGPT 内置 Codex/);
    assert.match(node('#agent-list').text, /钩子.*用户配置.*MemOS 钩子.*信任.*启用/s);
    assert.match(node('#agent-list').text, /1 个.*Hook/);
    assert.match(node('#agent-list').text, /\/hooks/);
    assert.doesNotMatch(node('#agent-list').text, /未检测到宿主|版本匹配|全部信任/);
    assert.doesNotMatch(node('#agent-list').text, /已接入/);
    status = 'active';
    const recheck = all(node('#agent-list')).find(item => item.textContent === '重新检查授权');
    assert.ok(recheck);
    await recheck.listeners.click!({ currentTarget: recheck });
    assert.match(node('#agent-list').text, /已接入/);
    assert.match(node('#agent-notice').text, /已接入/);
    assert.doesNotMatch(node('#agent-list').text, /逐项点击|个 MemOS Hook 待/);
    status = 'pending';
    host = undefined;
    issues = [{ eventName: 'PostCompact', reason: 'disabled' }];
    await context.app.changeAdapter({ id: 'codex-cli', name: 'Codex', installed: true }, 'repair', new Element());
    assert.match(node('#agent-notice').text, /待授权/);
    assert.doesNotMatch(node('#agent-notice').text, /已接入/);
    assert.match(node('#agent-list').text, /启用/);
    assert.doesNotMatch(node('#agent-list').text, /未检测到宿主/);
    issues = [{ eventName: 'Stop', reason: 'missing' }];
    await context.app.renderAgents();
    assert.match(node('#agent-list').text, /缺失.*更新接入配置/);
    unavailable = true;
    await context.app.renderAgents();
    assert.match(node('#agent-list').text, /待授权/);
    assert.doesNotMatch(node('#agent-list').text, /已接入/);
    assert.ok(requests.filter(path => path.endsWith('/authorization')).length >= 3);
  });
}

// viewer-space-create
{
  class Element {
    children: Element[] = []; value = ''; textContent = ''; hidden = false; disabled = false; required = false; className = ''; open = false; focused = false;
    listeners: Record<string, (...args: any[]) => any> = {}; attributes: Record<string, string> = {}; elements: Record<string, Element> = {};
    classList = { toggle() {} };
    tagName: string;
    constructor(tagName = 'div') { this.tagName = tagName; }
    append(...nodes: Element[]) { this.children.push(...nodes); }
    replaceChildren(...nodes: Element[]) { this.children = nodes; this.textContent = ''; }
    addEventListener(name: string, callback: (...args: any[]) => any) { this.listeners[name] = callback; }
    setAttribute(name: string, value: string) { this.attributes[name] = value; }
    getAttribute(name: string) { return this.attributes[name]; }
    removeAttribute(name: string) { delete this.attributes[name]; }
    querySelector(selector: string) { return selector.includes('submit') ? this.elements.submit : undefined; }
    querySelectorAll() { return Object.values(this.elements); }
    showModal() { this.open = true; }
    close() { this.open = false; this.listeners.close?.({ target: this }); }
    focus() { this.focused = true; }
  }
  type Request = { path: string; options: any; finish(body: unknown, status?: number): void; fail(error: Error): void };
  async function harness() {
    const nodes = new Map<string, Element>(), requests: Request[] = [], alerts: string[] = [];
    const node = (selector: string) => { if (!nodes.has(selector)) nodes.set(selector, new Element()); return nodes.get(selector)!; };
    const form = node('#project-form');
    form.elements = { agentType: new Element('select'), root: new Element('select'), spaceId: new Element('select'), spaceName: new Element('input'), submit: new Element('button') };
    nodes.set('#project-form select[name="agentType"]', form.elements.agentType);
    nodes.set('#project-form select[name="root"]', form.elements.root);
    nodes.set('#project-form input[name="spaceName"]', form.elements.spaceName);
    nodes.set('#project-form select[name="spaceId"]', form.elements.spaceId);
    const document = { querySelector: node, querySelectorAll: () => [], createElement: (tag: string) => new Element(tag), addEventListener() {} };
    (globalThis as any).document = document;
    // @ts-expect-error viewer is intentionally plain browser JavaScript
    const view = await import('../viewer/view.js');
    const source = (await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8')).replace(/^import .*?;\n/gm, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
    const context: any = { ...view, document, window: { location: { hash: '' }, scrollTo() {}, addEventListener() {}, alert(message: string) { alerts.push(message); } }, fetch: (path: string, options: any) => new Promise((resolve, reject) => requests.push({
      path, options, finish: (body, status = 200) => resolve({ ok: status < 400, status, json: async () => body }), fail: reject,
    })) };
    runInNewContext(source + `
    let reloadCount = 0;
    reload = async () => { reloadCount++; return true; };
    globalThis.app = { checkConnection, bindingMode: () => projectSpaceMode, setProjectSpaceMode, loadProjectOptions, displayProjectOptions, renderBindings, setReload(fn) { reload = fn; }, setBindings(bindings) { state.bindings = bindings; }, setConnected() { config.connectionConfigured = true; }, get reloadCount() { return reloadCount; },
      select(bindingStatus) { window.location.hash='#projects'; adapters=[{agentId:'codex-cli',name:'ChatGPT',installed:true}]; projectOptions=[{name:'First',root:'/first',bindingStatus}]; }
    };`, context);
    context.app.select(); form.elements.agentType.value = 'codex-cli'; form.elements.root.value = '/first';
    const event = (currentTarget: Element) => ({ currentTarget, target: currentTarget, preventDefault() {} });
    const submit = () => form.listeners.submit!(event(form));
    const click = (selector: string) => node(selector).listeners.click!(event(node(selector)));
    return { app: context.app, form, node, requests, alerts, submit, click };
  }
  const body = (request: Request) => JSON.parse(request.options.body);

  test('binding an existing Space is first by default and Home / End follow the tab order', async () => {
    const html = await readFile(new URL('../viewer/index.html', import.meta.url), 'utf8');
    const tabs = [...html.matchAll(/id="space-mode-(bind|create)"[^>]*aria-selected="(true|false)"/g)];
    assert.deepEqual(tabs.map(([, mode, selected]) => [mode, selected]), [['bind', 'true'], ['create', 'false']]);
    assert.ok(html.includes('role="tabpanel" aria-labelledby="space-mode-bind"'));
    const h = await harness();
    assert.equal(h.app.bindingMode(), 'bind');
    for (const [from,key,to] of [['bind','End','create'],['create','Home','bind']] as const) {
      h.node('#space-mode-'+from).listeners.keydown!({key,preventDefault(){}});
      assert.equal(h.app.bindingMode(), to);
      assert.equal(h.node('#space-mode-'+to).focused, true);
      assert.equal(h.node('#project-space-panel').getAttribute('aria-labelledby'), 'space-mode-'+to);
      assert.equal(h.node('#space-create-field').hidden,to==='bind');
      assert.equal(h.node('#space-bind-field').hidden,to==='create');
    }
  });

  test('the existing Space picker loads names and submits the selected ID for duplicate names', async () => {
    const h = await harness();
    h.app.setConnected();
    const loading = h.app.setProjectSpaceMode('bind');
    assert.equal(h.requests[0]?.path, '/api/memories/spaces?cached=1');
    assert.doesNotMatch(h.form.elements.spaceId.children[0]!.textContent, /正在读取/);
    h.requests[0]!.finish({ list: [{ space_id: 'space-a', space_name: 'Shared' }, { space_id: 'space-b', space_name: 'Shared' }] });
    await loading;
    assert.deepEqual(h.form.elements.spaceId.children.slice(1).map(option => [option.value, option.getAttribute('data-option-name')]), [
      ['space-a', 'Shared'], ['space-b', 'Shared'],
    ]);
    h.form.elements.spaceId.value = 'space-b';
    const submitted = h.submit();
    assert.deepEqual(body(h.requests[1]!), { name: 'First', root: '/first', agentType: 'codex-cli', spaceId: 'space-b' });
    h.requests[1]!.finish({ id: 'project', scopeId: 'scope' });
    await submitted;
  });

  test('binding filters match displayed names and directory names as the user types', async () => {
    const { app, node, form, requests } = await harness();
    const agent = node('#binding-agent'), directory = node('#binding-directory-name');
    const selectAgent = (value: string) => {
      agent.value = value;
      agent.listeners.change!();
    };
    const type = (value: string, isComposing = false) => {
      directory.value = value;
      directory.listeners.input!({ currentTarget: directory, isComposing });
    };
    const count = () => node('#project-list').children[0]?.children[1]?.children.length ?? 0;
    app.setBindings([
      { agentType: 'codex-cli', root: '/Team/Alpha', spaceIds: ['a','b'] },
      { agentType: 'codex-cli', root: '/Other/Alpha', spaceIds: ['c'], name: 'MemOS项目记忆' },
      { agentType: 'workbuddy', root: 'D:\\Team\\Beta\\', spaceIds: ['d'] },
      { agentType: 'hidden', root: '/Team/Gamma', spaceIds: ['e'], configured: false },
      { agentType: 'empty', root: '/Team/Delta', spaceIds: [] },
    ]);
    app.renderBindings();
    assert.deepEqual(agent.children.map(option => option.value), ['', 'codex-cli', 'workbuddy']);
    assert.equal(count(), 3);
    selectAgent('codex-cli'); assert.equal(count(), 2);
    type('  lPh  '); assert.equal(count(), 2);
    type('xiang', true); assert.equal(count(), 2);
    directory.value = '项目';
    directory.listeners.compositionend!({ currentTarget: directory });
    assert.equal(count(), 1);
    assert.equal(node('#project-list').children[0]!.children[1]!.children[0]!.children[1]!.textContent, 'MemOS项目记忆');
    selectAgent('workbuddy'); assert.equal(count(), 0);
    type('beta'); assert.equal(count(), 1);
    selectAgent(''); type('Team'); assert.equal(count(), 0);
    assert.equal(node('#project-list').children[0]?.textContent, '没有匹配的绑定关系');
    type(''); assert.equal(count(), 3);
    assert.equal(form.elements.agentType.value, 'codex-cli');
    assert.equal(form.elements.root.value, '/first');
    assert.equal(requests.length, 0);
  });

  test('binding pages show ten filtered projects, reset on search and clamp after removal', async () => {
    const { app, node, requests } = await harness();
    const bindings = Array.from({length: 28}, (_, i) => ({
      id: String(i), agentType: i % 2 ? 'workbuddy' : 'codex-cli', root: '/team/' + i, name: 'Project ' + i, spaceIds: ['a'],
    }));
    const rows = () => node('#project-list').children[0]!.children[1]!.children;
    const firstId = () => rows()[0]!.children[2]!.children[0]!.attributes['data-scope-id'];
    const pager = () => node('#binding-pages').children[0]!.children;
    const next = () => pager()[2]!.listeners.click!();
    app.setBindings(bindings); app.renderBindings();
    assert.equal(rows().length, 10); assert.equal(pager()[0]!.disabled, true);
    await next(); assert.equal(firstId(), '10');
    await next(); assert.equal(rows().length, 8); assert.equal(pager()[2]!.disabled, true);
    node('#binding-agent').value = 'workbuddy';
    node('#binding-agent').listeners.change!();
    assert.equal(firstId(), '1'); assert.equal(rows().length, 10);
    await next(); assert.equal(firstId(), '21'); assert.equal(rows().length, 4);
    const directory = node('#binding-directory-name');
    directory.value = 'Project';
    directory.listeners.input!({ currentTarget: directory });
    assert.equal(firstId(), '1');
    directory.value = '';
    directory.listeners.input!({ currentTarget: directory });
    node('#binding-agent').value = '';
    node('#binding-agent').listeners.change!();
    assert.equal(firstId(), '0');
    await next(); await next();
    app.setBindings(bindings.slice(0, 20)); app.renderBindings();
    assert.equal(firstId(), '10'); assert.equal(pager()[2]!.disabled, true);
    app.setBindings(bindings.slice(0, 10)); app.renderBindings();
    assert.equal(node('#binding-pages').children.length, 0);
    assert.equal(requests.length, 0);
  });

  test('Viewer explains a binding under another connection without exposing its Space IDs', async () => {
    const h = await harness();
    h.app.select('other-connection');
    h.app.setProjectSpaceMode('create');
    assert.equal(h.form.elements.submit.disabled,true);
    assert.match(h.node('#project-space-help').textContent,/其他云连接/);
    h.app.setProjectSpaceMode('bind');
    await h.submit();
    assert.equal(h.requests.length,0);
  });

  test('Viewer blocks active creation and re-enables both actions when unbound', async () => {
    const h = await harness();
    h.app.select('creating');
    h.app.setConnected();
    const loading = h.app.setProjectSpaceMode('bind');
    h.requests[0]!.finish({ list: [{ space_id: 'existing', space_name: 'Existing Space' }] });
    await loading;
    h.form.elements.spaceId.value = 'existing';
    h.app.setProjectSpaceMode('bind');
    assert.equal(h.form.elements.submit.disabled, true);
    await h.submit();
    assert.equal(h.requests.length, 1);
    h.app.setBindings([{ agentType: 'codex-cli', name: 'First', root: '/first', spaceIds: [], bindingStatus: 'unbound' }]);
    h.app.displayProjectOptions('codex-cli', [{ name: 'First', root: '/first', bindingStatus: 'creating' }]);
    h.form.elements.root.value = '/first';
    h.app.setProjectSpaceMode('create');
    assert.equal(h.form.elements.submit.disabled, false);
    assert.equal(h.node('#project-space-help').hidden, true);
    const checking = h.app.setProjectSpaceMode('bind');
    assert.equal(h.requests[1]?.path, '/api/memories/spaces?cached=1');
    h.requests[1]!.finish({ list: [{space_id:'existing', space_name:'Existing Space'}] });
    await checking;
    assert.equal(h.form.elements.spaceId.disabled, false);
    assert.equal(h.form.elements.submit.disabled, false);
    const binding = h.submit();
    assert.deepEqual(body(h.requests[2]!), { name: 'First', root: '/first', agentType: 'codex-cli', spaceId: 'existing' });
    h.requests[2]!.finish({ id: 'project', scopeId: 'scope' }); await binding;
    assert.equal(h.app.reloadCount, 1);
  });

  test('redrawing the same Agent refreshes a changed label and preserves the selection', async () => {
    const h = await harness();
    const select = h.form.elements.root;
    for (const [index,name] of ['初始名称','最新名称'].entries()) {
      const loading = h.app.loadProjectOptions();
      assert.equal(h.requests.length, index + 1);
      h.requests[index]!.finish([{hostProjectId:'one',root:'/same',name}]);
      await loading;
      assert.equal(select.children[1]!.getAttribute('data-option-name'), name);
      if (index === 0) select.value = 'one';
      else assert.equal(select.value,'one');
    }
  });

  test('the connection monitor refreshes a visible project list only on a name change', async () => {
    const h = await harness();
    for (const [index,revision] of [1,1,2,2].entries()) {
      const pending = h.app.checkConnection();
      h.requests[index]!.finish({projectNamesRevision:revision, pid:1});
      await pending;
    }
    assert.equal(h.app.reloadCount,1);
  });

  test('Claude groups share a binding but keep distinct picker selections', async () => {
    const h = await harness();
    h.form.elements.agentType.value = 'claude-code';
    const select = h.form.elements.root;
    const projects = [
      { root: '/shared', name: 'Shared', claudeSources: ['desktop', 'cli'] },
      { root: '/terminal', name: 'Terminal', claudeSources: ['cli'] },
      { root: '/legacy', name: 'Old' },
    ];
    h.app.setBindings([{ root: '/shared', agentType: 'claude-code', spaceIds: ['space'] }]);
    h.app.displayProjectOptions('claude-code', projects);
    const groups = select.children.slice(1);
    assert.deepEqual(groups.map(g => [g.getAttribute('label'), g.children.length]), [['Desktop', 1], ['CLI', 2], ['其他', 1]]);
    const [desktop, cli] = groups.map(g => g.children[0]!);
    assert.notEqual(desktop.value, cli.value);
    for (const option of [desktop, cli]) assert.match(option.textContent, /两端共用.*已绑定/);
    select.value = cli.value;
    h.app.setProjectSpaceMode('create');
    assert.match(h.node('#project-space-help').textContent, /Desktop.*CLI/);
    await h.submit();
    const confirmed = h.click('#space-create-confirm');
    assert.deepEqual(body(h.requests[0]!), { name: 'Shared', root: '/shared', agentType: 'claude-code', spaceName: '' });
    h.requests[0]!.finish({ id: 'shared', scopeId: 'scope' });
    await confirmed;
    h.app.setBindings([]);
    h.app.displayProjectOptions('claude-code', projects);
    for (const group of select.children.slice(1, 3)) assert.doesNotMatch(group.children[0]!.textContent, /已绑定/);
  });

  test('two ChatGPT projects in the same directory can be selected and bound independently', async () => {
    const h = await harness();
    h.app.displayProjectOptions('codex-cli', [
      { hostProjectId: 'one', name: 'Design', root: '/work' },
      { hostProjectId: 'two', name: 'Research', root: '/work' },
    ]);
    assert.deepEqual(h.form.elements.root.children.slice(1).map(option => option.value), ['one', 'two']);
    h.form.elements.root.value = 'two';
    h.app.setProjectSpaceMode('create');
    assert.equal(h.form.elements.submit.disabled, false);
    await h.submit();
    const confirming = h.click('#space-create-confirm');
    assert.deepEqual(body(h.requests[0]!), { name: 'Research', root: '/work', agentType: 'codex-cli', hostProjectId: 'two', spaceName: '' });
    h.requests[0]!.finish({ id: 'project', scopeId: 'scope' });
    await confirming;
  });

  test('the Space limit is reported beside the project form, without alerts or writes', async () => {
    const h = await harness();
    h.app.setProjectSpaceMode('create');
    h.app.displayProjectOptions('codex-cli', [{ root: '/first', name: 'First', spaceIds: Array.from({length:20}, (_, i) => String(i)) }]);
    h.form.elements.root.value = '/first';
    await h.submit();
    assert.deepEqual(h.alerts, []);
    assert.equal(h.requests.length, 0);
    assert.equal(h.node('#space-create-dialog').open, false);
    assert.match(h.node('#project-binding-result').textContent, /20个/);
  });

  test('a committed Space binding is never resubmitted when the page reload fails', async () => {
    for (const refresh of [async () => false, async () => { throw new Error('offline'); }]) {
      const h = await harness();
      h.app.setReload(refresh);
      h.app.setProjectSpaceMode('create');
      h.form.elements.spaceName.value = 'First';
      await h.submit();
      const confirming = h.click('#space-create-confirm');
      h.requests[0]!.finish({ id: 'project', scopeId: 'scope', spaceId: 'S' });
      await confirming;
      assert.equal(h.requests.length, 1);
      assert.equal(h.node('#space-create-dialog').open, false);
      assert.equal(h.form.elements.spaceName.value, '');
      assert.match(h.node('#project-binding-result').textContent, /已绑定.*刷新失败/);
      assert.deepEqual(h.alerts, []);
    }
  });

  test('a known created Space ID survives binding failure and retry uses only existing binding', async () => {
    const h = await harness(); h.app.setProjectSpaceMode('create'); h.form.elements.spaceName.value = '已创建空间'; await h.submit();
    h.app.setConnected();
    const confirming = h.click('#space-create-confirm');
    assert.deepEqual(body(h.requests[0]!), { name: 'First', root: '/first', agentType: 'codex-cli', spaceName: '已创建空间' });
    h.requests[0]!.finish({ error: '已创建，绑定失败', spaceId: 'created-space' }, 400); await confirming;
    assert.equal(h.form.elements.spaceId.value, 'created-space');
    assert.equal(h.form.elements.spaceId.disabled, false);
    assert.equal(h.form.elements.spaceName.disabled, true);
    assert.equal(h.node('#space-create-dialog').open, false);
    assert.match(h.node('#project-binding-result').textContent, /created-space/);
    const refreshing = h.app.setProjectSpaceMode('bind');
    h.requests[1]!.finish({ list: [] });
    await refreshing;
    assert.equal(h.form.elements.spaceId.value, 'created-space');
    assert.match(h.node('#project-binding-result').textContent, /created-space/);
    const retry = h.submit();
    assert.equal(h.requests.length, 3);
    assert.deepEqual(body(h.requests[2]!), { name: 'First', root: '/first', agentType: 'codex-cli', spaceId: 'created-space' });
    h.requests[2]!.finish({ id: 'project', scopeId: 'scope' }); await retry;
    assert.equal(h.app.reloadCount, 1);
  });
}
