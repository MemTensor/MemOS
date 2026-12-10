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
    focus() {}
    setAttribute() {} querySelector() { return this.elements.submit; }
    get text(): string { return this.textContent + this.children.map(node => node.text).join(''); }
  }
  async function harness() {
    const nodes = new Map<string, Element>();
    const node = (id: string) => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id)!; };
    const form = node('#config-form');
    for (const name of ['apiKey', 'userId', 'historyUploadConfirmCount', 'historyLookbackCount', 'historyLookbackUnit', 'historyTurnLimit', 'submit']) {
      const field = new Element(); field.name = name; form.elements[name] = field;
    }
    const document = { querySelector: node, querySelectorAll: () => [], createElement: () => new Element(), addEventListener() {} };
    (globalThis as any).document = document;
    // @ts-expect-error Viewer is plain browser JavaScript.
    const view = await import('../viewer/view.js');
    let savedKey = 'abcdefghijkl';
    let revealKey = async () => ({ apiKey: savedKey });
    const requests: { path: string; options: any }[] = [];
    const source = (await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8')).replace(/^import .*?;\n/, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
    const context: any = { ...view, document, window: { location: { hash: '' }, addEventListener() {} }, fetch: async (path: string, options: any) => {
      requests.push({ path, options });
      if (path === '/api/config/reveal-key') return { ok: true, json: revealKey };
      const body = JSON.parse(options.body);
      if (body.apiKey !== undefined) savedKey = body.apiKey;
      return { ok: true, json: async () => ({ ...body, historyLimits: { days: 92, months: 3, turns: 50000 }, apiKey: undefined, apiKeyLength: savedKey.length, keyConfigured: !!savedKey }) };
    } };
    runInNewContext(source + `\nreload = async () => {}; globalThis.app = { setConfig(next) { config = next; }, renderSettings };`, context);
    context.app.setConfig({ authMode: 'token', baseUrl: 'https://example.invalid/api/openmem/v1', userId: 'user', uploadMaxTokens: 39000, historyLookback: { count: 7, unit: 'days' }, historyTurnLimit: 1000, historyLimits: { days: 92, months: 3, turns: 50000 }, historyUploadConfirmCount: 100, connectionConfigured: true, keyConfigured: true, apiKeyLength: 12 });
    return { app: context.app, form, requests, clear: node('#clear-api-key'), toggle: node('#toggle-api-key'),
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
      historyUploadConfirmCount: 100, historyLookback: { count: 2, unit: 'months' }, historyTurnLimit: 2400,
    });
  });
}

// viewer-history
{
  class Element {
    children: Element[] = []; textContent = ''; className = ''; hidden = false; disabled = false;
    open = false; returnValue = ''; focused = false;
    listeners: Record<string, (...args:any[])=>any> = {}; attributes:Record<string,string> = {};
    append(...nodes:Element[]) { this.children.push(...nodes); }
    replaceChildren(...nodes:Element[]) { this.children=nodes;this.textContent=''; }
    addEventListener(name:string,callback:(...args:any[])=>any) { this.listeners[name]=callback; }
    setAttribute(name:string,value:string) { this.attributes[name]=value; }
    showModal() { this.open = true; }
    close(value = this.returnValue) { if (!this.open) return; this.returnValue = value; this.open = false; this.listeners.close?.(); }
    focus() { this.focused = true; }
    get text():string { return this.textContent+this.children.map(node=>node.text).join(''); }
  }
  async function harness() {
    const nodes=new Map<string,Element>(),requests:Array<{path:string;options:any;finish(body:unknown,status?:number):void;fail(error:Error):void}>=[],timers=new Map<number,()=>Promise<void>>();
    let timer=0;
    const node=(selector:string)=>{if(!nodes.has(selector))nodes.set(selector,new Element());return nodes.get(selector)!;};
    const document={createElement:()=>new Element(),querySelector:node,querySelectorAll:()=>[],addEventListener(){}};
    (globalThis as any).document=document;
    // @ts-expect-error viewer is intentionally plain browser JavaScript
    const view=await import('../viewer/view.js');
    const source=(await readFile(new URL('../viewer/app.js',import.meta.url),'utf8')).replace(/^import .*?;\n/,'').replace(/\nreload\(\)\.catch\([\s\S]*$/,'');
    const context:any={...view,document,window:{location:{hash:''},scrollTo(){},addEventListener(){},confirm(){throw new Error('System confirmation is forbidden');}},setTimeout:(callback:()=>Promise<void>)=>{timers.set(++timer,callback);return timer;},clearTimeout:(id:number)=>timers.delete(id),fetch:(path:string,options:any)=>new Promise((resolve,reject)=>requests.push({path,options,finish:(body,status=200)=>resolve({ok:status===200,status,json:async()=>body}),fail:reject}))};
    runInNewContext(source+`\nglobalThis.app={setState(next){state=next;window.location.hash='#projects';},changeHistory,renderBindings,pollProjects};`,context);
    return {app:context.app,node,requests,view,timers};
  }
  const flush=()=>new Promise(resolve=>setImmediate(resolve));
  const state=(scope:any)=>({bindings:[{...structuredClone(scope),history:{historyUploadConfirmCount:100,...structuredClone(scope.history)}}],projects:[{id:'wrong-project',name:'不应显示'}],sessions:[],tasks:[],batches:[],recalls:[],diagnostics:[]});
  const scope={id:'agent/project',agentType:'codex-cli',name:'当前绑定',spaceIds:['space'],history:{status:'ready',pending:1,uploading:false,canUpload:true}};

  test('101 independent records confirmed by the user submit once regardless of Space count',async()=>{
    const h=await harness(),current=structuredClone(scope);
    h.app.setState(state(current));const operation=h.app.changeHistory(current,new Element(),false);
    h.requests[0].finish(state({...scope,spaceIds:['A','B'],history:{...scope.history,status:'ready',pending:101}}).bindings);await flush();
    assert.equal(h.node('#history-upload-dialog').open,true);
    assert.match(h.node('#history-upload-count').text,/101/);
    assert.equal(h.node('#history-upload-project').text,scope.name);
    assert.equal(h.node('#history-upload-cancel').focused,true);
    assert.equal(h.requests.length,1);
    h.node('#history-upload-dialog').close('upload');await flush();
    assert.equal(h.requests[1].path,'/api/projects/agent%2Fproject/history');h.requests[1].finish({});await flush();
    h.requests[2].finish(state({...scope,history:{status:'ready',pending:0,recordCount:101,uploading:false}}).bindings);await operation;
    assert.match(h.node('#project-list').text,/已完成/);assert.equal(h.requests.filter(r=>r.options?.method==='POST').length,1);
  });

  test('automatic status is per Space, shows skips and errors, and polls until all jobs finish', async () => {
    const h = await harness();
    const automatic = [
      {spaceId:'space-1', phase:'scan', skippedTurns:0, skippedMessages:0},
      {spaceId:'space-2', phase:'upload', skippedTurns:2, skippedMessages:3},
      {spaceId:'space-3', phase:'done', skippedTurns:0, skippedMessages:0},
      {spaceId:'space-4', phase:'failed', skippedTurns:0, skippedMessages:0, error:'source unavailable'},
    ];
    const project = {...scope, spaceIds:automatic.map(job => job.spaceId), history:{...scope.history,automatic}};
    h.app.setState(state(project));
    h.app.renderBindings();
    const list = h.node('#project-list');
    assert.match(list.text,/space-1 · 扫描中/);
    assert.match(list.text,/space-2 · 上传中 · 跳过 2 轮、3 条消息/);
    assert.match(list.text,/space-3 · 已完成/);
    assert.match(list.text,/space-4 · 失败 · source unavailable/);
    assert.match(list.text,/上传历史/);
    assert.match(list.text,/扫描历史/);
    // @ts-expect-error viewer is intentionally plain browser JavaScript
    const {setLanguage} = await import('../viewer/i18n.js');
    try {
      setLanguage('en',list);
      assert.match(list.text,/space-2 · Uploading · Skipped 2 turns and 3 messages/);
    } finally { setLanguage('zh',list); }
    h.app.pollProjects();
    assert.equal(h.timers.size,1);
    const [id,callback] = [...h.timers][0]!;
    h.timers.delete(id);
    const poll = callback();
    assert.equal(h.requests[0]!.path,'/api/bind');
    h.requests[0]!.finish(state({...project, history:{...project.history, automatic:automatic.map(job => ({...job,phase:'done'}))}}).bindings);
    await poll;
    assert.equal(h.timers.size,0);
  });
}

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
  test('Viewer keeps Codex pending until recheck confirms trust and never treats a failed check as active', async () => {
    const nodes = new Map<string, Element>();
    const node = (id: string) => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id)!; };
    const document = { querySelector: node, querySelectorAll: () => [], createElement: () => new Element(), addEventListener() {} };
    (globalThis as any).document = document;
    // @ts-expect-error Viewer is browser JavaScript.
    const view = await import('../viewer/view.js');
    let status = 'pending', unavailable = false;
    const requests: string[] = [];
    const source = (await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8'))
      .replace(/^import .*?;\n/, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
    const context: any = { ...view, document, window: { location: { hash: '#agents' }, addEventListener() {} },
      fetch: async (path: string) => {
        requests.push(path);
        if (unavailable && path.endsWith('/authorization')) throw new Error('offline');
        return { ok: true, json: async () => path === '/api/adapters'
          ? [{ id: 'codex-cli', name: 'Codex', installed: true, limitations: ['Hook trust'] }]
          : path.endsWith('/authorization') ? { status } : { installed: true, authorization: { status } } };
      } };
    runInNewContext(source + '\nreload = renderAgents; globalThis.app = { renderAgents, changeAdapter };', context);
    await context.app.renderAgents();
    assert.match(node('#agent-list').text, /待授权/);
    assert.match(node('#agent-list').text, /Settings.*Hooks/);
    assert.doesNotMatch(node('#agent-list').text, /接入已生效/);
    status = 'active';
    const recheck = all(node('#agent-list')).find(item => item.textContent === '重新检查授权');
    assert.ok(recheck);
    await recheck.listeners.click!({ currentTarget: recheck });
    assert.match(node('#agent-list').text, /接入已生效/);
    assert.match(node('#agent-notice').text, /接入已生效/);
    status = 'pending';
    await context.app.changeAdapter({ id: 'codex-cli', name: 'Codex', installed: true }, 'repair', new Element());
    assert.match(node('#agent-notice').text, /待授权/);
    assert.doesNotMatch(node('#agent-notice').text, /接入已生效/);
    unavailable = true;
    await context.app.renderAgents();
    assert.match(node('#agent-list').text, /授权待核验/);
    assert.doesNotMatch(node('#agent-list').text, /接入已生效/);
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
    form.elements = { agentType: new Element('select'), root: new Element('select'), spaceId: new Element('input'), spaceName: new Element('input'), domain: new Element('select'), submit: new Element('button') };
    nodes.set('#project-form select[name="agentType"]', form.elements.agentType);
    nodes.set('#project-form select[name="root"]', form.elements.root);
    nodes.set('#project-form input[name="spaceName"]', form.elements.spaceName);
    nodes.set('#project-form input[name="spaceId"]', form.elements.spaceId);
    nodes.set('#project-form select[name="domain"]', form.elements.domain);
    form.elements.domain.value = '编程';
    const document = { querySelector: node, querySelectorAll: () => [], createElement: (tag: string) => new Element(tag), addEventListener() {} };
    (globalThis as any).document = document;
    // @ts-expect-error viewer is intentionally plain browser JavaScript
    const view = await import('../viewer/view.js');
    const source = (await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8')).replace(/^import .*?;\n/, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
    const context: any = { ...view, document, window: { location: { hash: '' }, scrollTo() {}, addEventListener() {}, alert(message: string) { alerts.push(message); } }, fetch: (path: string, options: any) => new Promise((resolve, reject) => requests.push({
      path, options, finish: (body, status = 200) => resolve({ ok: status < 400, status, json: async () => body }), fail: reject,
    })) };
    runInNewContext(source + `
    let reloadCount = 0;
    reload = async () => { reloadCount++; };
    globalThis.app = { setProjectSpaceMode, loadProjectOptions, setBindings(bindings) { state.bindings = bindings; }, get reloadCount() { return reloadCount; },
      select() { window.location.hash='#projects'; adapters=[{agentId:'codex-cli',name:'Codex CLI',installed:true}]; projectOptions=[{name:'First',root:'/first'}]; }
    };`, context);
    context.app.select(); form.elements.agentType.value = 'codex-cli'; form.elements.root.value = '/first';
    const event = (currentTarget: Element) => ({ currentTarget, target: currentTarget, preventDefault() {} });
    const submit = () => form.listeners.submit!(event(form));
    const click = (selector: string) => node(selector).listeners.click!(event(node(selector)));
    return { app: context.app, form, node, requests, alerts, submit, click };
  }
  const body = (request: Request) => JSON.parse(request.options.body);

  test('a known created Space ID survives binding failure and retry uses only existing binding', async () => {
    const h = await harness(); h.app.setProjectSpaceMode('create'); h.form.elements.spaceName.value = '已创建空间'; await h.submit();
    const confirming = h.click('#space-create-confirm');
    h.requests[0]!.finish({ error: '已创建，绑定失败', spaceId: 'created-space' }, 400); await confirming;
    assert.equal(h.form.elements.spaceId.value, 'created-space');
    assert.equal(h.form.elements.spaceId.disabled, false);
    assert.equal(h.form.elements.spaceName.disabled, true);
    assert.equal(h.node('#space-create-dialog').open, false);
    assert.match(h.node('#notice').textContent, /created-space/);
    const retry = h.submit();
    assert.equal(h.requests.length, 2);
    assert.deepEqual(body(h.requests[1]!), { name: 'First', root: '/first', agentType: 'codex-cli', spaceId: 'created-space' });
    h.requests[1]!.finish({ id: 'project', scopeId: 'scope' }); await retry;
    assert.equal(h.app.reloadCount, 1);
  });
}
