import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';
import MarkdownIt from 'markdown-it';
import { LOCAL_API_VERSION } from '../src/runtime/revision.ts';

// viewer
{
  // Minimal DOM checks text-only rendering without adding a browser runtime dependency.
  class Node {
    tagName: string; children: Node[] = []; attributes: Record<string, string> = {}; textContent = ''; className = ''; hidden = false; open?: boolean;
    listeners: Record<string, (...args: any[]) => any> = {};
    constructor(tag: string) { this.tagName = tag; }
    append(...children: Node[]) { this.children.push(...children); }
    addEventListener(name: string, callback: (...args: any[]) => any) { this.listeners[name] = callback; }
    setAttribute(name: string, value: string) { this.attributes[name] = value; }
    set innerHTML(_value: string) { throw new Error('Unsafe HTML write'); }
    get text(): string { return this.textContent + this.children.map((child) => child.text).join(''); }
  }
  (globalThis as any).document = { createElement: (tag: string) => new Node(tag), createElementNS: (_namespace: string, tag: string) => new Node(tag) };
  // @ts-expect-error viewer is deliberately plain browser JavaScript
  const view = await import('../viewer/view.js');
  const renderTurn = (traces: unknown[], open = true): Node =>
    view.taskTurnInline({ traces }, 1, '2026-10-01T12:00:00Z', open);
  const byClass = (root: Node, name: string) => all(root).filter(node => node.className.split(' ').includes(name));

  test('trace details preserve full malicious-looking content as text', () => {
    const payload = { message: '<img src=x onerror="alert(1)">', tool: 'complete\n'.repeat(15000), nested: { secretLookingText: '<script>test</script>' } };
    const rendered = renderTurn([{ message: { role: 'tool', tool_call_id: 'call-1', content: JSON.stringify(payload) } }]);
    assert.ok(rendered);
    assert.equal(byClass(rendered, 'trace-tool').length, 1);
    assert.ok(all(rendered).some(node => node.tagName === 'pre' && node.textContent === JSON.stringify(payload, null, 2)));
    assert.ok(!all(rendered).some((child) => child.tagName === 'img' || child.tagName === 'script'));
  });

  const all=(node:Node):Node[]=>[node,...node.children.flatMap(all)];

  const call = (id: string) => ({ role: 'assistant', chat_time: '2026-10-01T12:00:00Z',
    tool_calls: [{ id, function: { name: 'lookup-' + id, arguments: '{"query":"one"}' } }] });
  const result = (id: string) => ({ role: 'tool', tool_call_id: id, content: 'result-' + id, chat_time: '2026-10-01T12:00:00.127Z' });

  test('turn and execution controls are independent and preserve the complete tool payload', () => {
    const card = renderTurn([{ message: { role: 'user', content: 'question' } },
      { message: { ...call('a'), reasoning_content: 'summary' } }, { message: result('a') },
      { message: { role: 'assistant', content: 'reply' } }], false);
    const toggle = byClass(card, 'trace-toggle')[0]!;
    assert.equal(toggle.attributes['aria-expanded'], 'false');
    assert.match(card.text, /question/);
    toggle.listeners.click!();
    const tools = byClass(card, 'trace-tool');
    assert.equal(tools.length, 1);
    assert.equal(byClass(tools[0]!, 'trace-payload').length, 2);
    assert.match(tools[0]!.text, /已返回结果.*返回间隔 127 ms/);
    assert.match(card.text, /question.*summary.*lookup-a.*result-a.*reply/s);
    const execution = byClass(card, 'trace-execution-toggle')[0]!;
    execution.listeners.click!();
    assert.equal(execution.attributes['aria-expanded'], 'false');
    assert.ok(byClass(card, 'trace-tools')[0]!.hidden);
    assert.ok(!byClass(card, 'trace-answer')[0]!.hidden);
    toggle.listeners.click!(); toggle.listeners.click!();
    assert.equal(byClass(card, 'trace-tool').length, 1);
    assert.ok(byClass(card, 'trace-thinking')[0]!.hidden);
  });

  test('interleaved calls keep their result position and never match other agents or ambiguous IDs', () => {
    const card = renderTurn([{ message: call('a') }, { message: call('b') },
      { message: { role: 'assistant', content: 'intermediate' } },
      { message: { ...result('b'), is_error: true } }, { message: result('a') },
      { message: call('c') }, { message: result('c'), agentPath: 'child' },
      { message: call('d') }, { message: call('d') }, { message: result('d') }]);
    const cards = byClass(card, 'trace-tool');
    assert.equal(cards.length, 9);
    assert.match(cards[0]!.text, /#1.*已返回结果/);
    assert.match(cards[1]!.text, /#2.*执行出错/);
    assert.match(cards[2]!.text, /#2.*result-b/s);
    assert.match(cards[3]!.text, /#1.*result-a/s);
    assert.match(card.text, /lookup-a.*lookup-b.*intermediate.*result-b.*result-a/s);
    for (const index of [4, 6, 7]) assert.match(cards[index]!.text, /暂无结果/);
    assert.match(card.text, /child/);
  });

  test('structured blocks preserve redaction, image placeholders, and explicit durations without invented timestamps', () => {
    const card = renderTurn([{ message: { role: 'user', content: [{ type: 'image', image_url: 'data:image/png;base64,SECRET' }] } },
      { message: { role: 'assistant', content: [{ type: 'redacted_thinking' }, { type: 'tool_use', id: 'x', name: 'read', input: {} }] } },
      { message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'x', content: 'done', duration_ms: 35, success: true }] } }]);
    assert.match(card.text, /宿主未提供可读的思考内容/);
    assert.match(card.text, /成功.*耗时 35 ms/);
    assert.doesNotMatch(card.text, /SECRET|返回间隔/);
    assert.equal(byClass(card, 'trace-user').length, 1);
  });

  test('binding relationships render only Agent, working directory and Space columns', () => {
    const previous = (globalThis as any).document;
    (globalThis as any).document = { createElement: (tag: string) => new Node(tag) };
    try {
      let opened: unknown;
      const scope = { id: 'scope', agentType: 'codex-cli', name: '当前项目', root: '/project', spaceIds: ['space'],
        history: { status: 'ready', pending: 101, canUpload: true, automatic: [{ spaceId: 'space', phase: 'upload' }] } };
      const table = view.projectBindingTable([scope], [{ agentId: 'codex-cli', name: 'ChatGPT' }], (project: unknown) => { opened = project; }) as Node;
      const rows = all(table).filter(node => node.tagName === 'tr');
      assert.deepEqual(rows[0]!.children.map(node => node.text), ['Agent', '工作目录', '已绑定 Space']);
      assert.equal(rows[1]!.children.length, 3);
      assert.doesNotMatch(table.text, /历史会话上传|自动补传|上传历史|扫描历史/);
      const buttons = all(table).filter(node => node.tagName === 'button');
      assert.equal(buttons.length, 1);
      buttons[0]!.listeners.click!();
      assert.equal(opened, scope);
      assert.equal(view.statusLabel('local_only').toString(), '仅本地保留');
    } finally { (globalThis as any).document = previous; }
  });

  test('trace cards show the source message time and leave missing times explicit', () => {
    const capture = '2026-12-08T12:00:00Z', chat = '2026-10-01T12:00:00Z';
    const base = { createdAt: capture, message: { role: 'user', content: 'hello' } };
    const card = view.taskTurnInline({ traces: [
      { ...base, message: { ...base.message, chat_time: chat } },
      { ...base, message: { ...base.message, chat_time: 'invalid' } },
      base,
    ] }, 1, '');
    assert.deepEqual(all(card).filter(node => node.tagName === 'time').map(node => node.text), [
      view.dateText(new Date(chat), true).toString(), view.t('原始时间缺失').toString(), view.t('原始时间缺失').toString(),
    ]);
  });
}

// viewer-memories
{
  class Element {
    children: Element[] = []; value = ''; className = ''; hidden = false; disabled = false; inert = false; open = false; focused = false; isConnected = true;
    attributes: Record<string, string> = {}; dataset: Record<string, string> = {}; elements: Record<string, Element> = {};
    listeners: Record<string, (...args: any[]) => any> = {}; classList = { toggle() {} }; private content = '';
    tagName: string; scrollHeight = 0; clientHeight = 0;
    constructor(tagName = 'div') { this.tagName = tagName; }
    set textContent(value: string) { this.content = value; this.children = []; }
    get textContent(): string { return this.content + this.children.map(child => child.textContent).join(''); }
    set innerHTML(_value: string) { throw new Error('Unsafe HTML write'); }
    append(...children: Element[]) { this.children.push(...children); }
    replaceChildren(...children: Element[]) { this.content = ''; this.children = children; }
    addEventListener(name: string, callback: (...args: any[]) => any) { this.listeners[name] = callback; }
    setAttribute(name: string, value: string) {
      this.attributes[name] = value;
      if (name.startsWith('data-')) this.dataset[name.slice(5).replace(/-([a-z])/g, (_, letter) => letter.toUpperCase())] = value;
    }
    getAttribute(name: string) { return this.attributes[name]; }
    removeAttribute(name: string) { delete this.attributes[name]; }
    querySelectorAll(selector: string): Element[] {
      const match = (node: Element) => selector.split(',').some(part => {
        part = part.trim();
        if (part.startsWith('.')) return node.className.split(' ').includes(part.slice(1));
        const attribute = part.match(/^\[([^=\]]+)(?:=["']?([^"'\]]+)["']?)?\]$/);
        if (attribute) return attribute[2] === undefined ? attribute[1]! in node.attributes : node.attributes[attribute[1]!] === attribute[2];
        return node.tagName.toLowerCase() === part.toLowerCase();
      });
      return this.children.flatMap(child => [...(match(child) ? [child] : []), ...child.querySelectorAll(selector)]);
    }
    querySelector(selector: string) { return this.querySelectorAll(selector)[0] ?? null; }
    contains(node: Element): boolean { return this === node || this.children.some(child => child.contains(node)); }
    showModal() { this.open = true; }
    close() { this.open = false; this.listeners.close?.({ target: this }); }
    focus() { this.focused = true; }
    click() { if (!this.disabled) return this.listeners.click?.({ currentTarget: this, target: this }); }
  }

  const page = (field: string, items: unknown[], current = 1, total = items.length) =>
    ({ [field]: items, current, size: 10, pages: Math.ceil(total / 10), total });
  const topicRows = [
    {id:'topic_1', space_id:'space/a', space_name:'研发', project_roots:['/dev/first','/dev/second'], topic_name:'版本发布', topic_description:'发布说明', topic_summary:'发布摘要'},
    {id:'topic_2', space_id:'b', space_name:'运营', project_roots:[], topic_name:'上线通知', topic_summary:'上线摘要'},
  ];
  const topics = page('topic_detail_list', topicRows);
  const entry = (label: string) => page('entry_detail_list', [{id:'entry',content:label,time:'2026-01-01T00:00:00Z'}]);
  const filterOptions = {agents:['codex','claude'],agent_names:{codex:'ChatGPT'},projects:[
    {id:'p1',name:'工程',root:'/dev/one',agent_types:['codex']}, {id:'p2',name:'工程',root:'/dev/two',agent_types:['claude']},
  ],space_bindings:[
    {space_id:'space/a', project_id:'p1', agent_type:'codex'}, {space_id:'b', project_id:'p2', agent_type:'claude'},
  ]};
  const defaultSpaces = topicRows.map(({space_id, space_name, project_roots}) => ({space_id, space_name, project_roots}));
  async function harness(handler: (path: string, options: RequestInit) => unknown,
    health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0}, spaces = defaultSpaces, filters = filterOptions) {
    const nodes = new Map<string, Element>(), requests: string[] = [];
    const timers: (() => void)[] = [];
    let verifyScope: (() => Response) | undefined;
    const windowListeners: Record<string, () => Promise<void>> = {};
    const delays: number[] = [];
    const cancelled = new Set<number>();
    const events: Record<string, () => Promise<void>> = {};
    const node = (selector: string) => {
      if (!nodes.has(selector)) nodes.set(selector, new Element());
      return nodes.get(selector)!;
    };
    const form = node('#project-form');
    form.elements = {agentType:node('#project-form select[name="agentType"]'),root:new Element('select'),spaceName:new Element('input'),spaceId:new Element('select')};
    const submit = new Element('button');
    form.querySelector = () => submit;
    node('#pause-overview').hidden = true;
    const document = {querySelector: node, querySelectorAll: () => [], createElement: (tag: string) => new Element(tag),
      createTextNode: (text: string) => Object.assign(new Element('#text'), {textContent: text}),
      createElementNS: (_ns: string, tag: string) => new Element(tag), hidden: false,
      addEventListener(name: string, callback: () => Promise<void>) { events[name] = callback; }, body: new Element('body')};
    (globalThis as any).document = document;
    // @ts-expect-error viewer intentionally uses plain browser JavaScript
    const view = await import('../viewer/view.js');
    const source = (await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8'))
      .replace(/^import .*?;\n/gm, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
    // @ts-expect-error Browser pager is plain JavaScript.
    const { TopicPager } = await import('../viewer/topic-pager.js');
    const context: any = {...view, MarkdownIt, TopicPager, document, Date, URLSearchParams, AbortController, AbortSignal,
      clearTimeout(id: number) { cancelled.add(id); }, setTimeout(callback: () => void, delay: number) { delays.push(delay); return timers.push(callback); }, window:{location:{hash:'#memories'},
        addEventListener(name: string, fn: () => Promise<void>) { windowListeners[name] = fn; }},
      fetch: async (path: string, options: RequestInit) => {
        requests.push(path);
        if (path === '/api/memories/spaces?cached=1') return Response.json({list:spaces});
        const match = new Headers(options.headers).get('If-Match');
        if (path.startsWith('/api/memories/topic-scope')) {
          const etag = '"scope-' + health.spaceAccessRevision + '"';
          if (match && verifyScope) return verifyScope();
          if (match) return new Response(null, {status: match === etag ? 204 : 412});
          return Response.json({spaces}, {headers: {ETag:etag}});
        }
        const data = path === '/api/config' && context.window.location.hash !== '#overview' ? {connectionConfigured:true} : path === '/api/health' ? health :
          path === '/api/memories/filters' ? filters : await handler(path, options);
        if (data instanceof Response) return data;
        if (data === topics && path.startsWith('/api/memories/topics?')) {
          const id = new URL(path, 'http://viewer').searchParams.get('space_id');
          return Response.json(page('topic_detail_list', topicRows.filter(row => row.space_id === id)));
        }
        return {ok: true, json: async () => data};
      }};
    runInNewContext(source + '\nglobalThis.monitor = monitorConnection; globalThis.check = checkConnection; globalThis.start = reload; globalThis.queryAt = memoryQuery;', context);
    const click = (selector: string, label: string) => {
      const target = node(selector).querySelectorAll('button').find(item => item.textContent.includes(label));
      assert.ok(target, label); return target.click();
    };
    const openAll = async () => {
      await context.start();
      await node('#memory-all-spaces').click();
    };
    return {timers, delays, cancelled, events, document, monitor:context.monitor, windowListeners, openAll, verify(fn: () => Response) { verifyScope = fn; },
      check: context.check, start: context.start, queryAt: context.queryAt, node, requests, click, window: context.window};
  }
  test('Space detail shows every local Agent and project binding, independent of list filters', async () => {
    const filters = {
      ...filterOptions,
      agent_names: { codex: 'ChatGPT', claude: 'Claude Code' },
      projects: [
        ...filterOptions.projects,
        { id: 'p3', name: '官网', root: '/dev/one', agent_types: ['claude'] },
        { id: 'p4', name: '设计', root: '/dev/one', agent_types: ['codex'] },
        { id: 'p5', name: '策划', root: '', agent_types: ['codex'] },
      ],
      space_bindings: [
        ...filterOptions.space_bindings,
        { space_id: 'space/a', project_id: 'p3', agent_type: 'claude' },
        { space_id: 'space/a', project_id: 'p4', agent_type: 'codex' },
        { space_id: 'space/a', project_id: 'p5', agent_type: 'codex' },
      ],
    };
    const h = await harness(() => topics, undefined, [...defaultSpaces, { space_id: 'empty', space_name: '空空间', project_roots: [] }], filters);
    const control = h.node('#memory-space-binding-control');
    await h.start();
    h.node('#memory-agent').value = 'codex';
    await h.node('#memory-agent').listeners.change!();
    await h.click('#memory-spaces', '研发');
    const toggle = control.querySelector('button');
    assert.deepEqual(toggle?.children.map(item => item.textContent), ['本机绑定', 'ChatGPT · Claude Code']);
    assert.equal(toggle?.getAttribute('popovertarget'), 'memory-space-bindings');
    const bindings = control.querySelector('[popover]');
    assert.ok(bindings);
    assert.deepEqual(bindings.querySelectorAll('li').map(row => row.children.map(item => item.textContent)), [
      ['ChatGPT', '工程', '/dev/one'],
      ['Claude Code', '官网', '/dev/one'],
      ['ChatGPT', '设计', '/dev/one'],
      ['ChatGPT', '策划', '未记录工作目录'],
    ]);
    await h.node('#memory-back').click();
    assert.equal(control.textContent, '');
    h.node('#memory-agent').value = '';
    await h.node('#memory-agent').listeners.change!();
    await h.click('#memory-spaces', '空空间');
    assert.equal(control.textContent, '本机暂无绑定');
    assert.equal(control.querySelector('button'), null);
  });

  test('the Topic drawer renders Markdown and keeps user-supplied HTML inert', async () => {
    const description = [
      '**Current approach**', '合并到 `upstream/project-memory`。',
      '', '**Latest progress**', '- 更新 Viewer', '- [详情](https://example.org)',
      '', '<img src=x onerror="test">', '', '[脚本](javascript:bad) [本地文件](file:///tmp/example)',
    ].join('\n');
    const records = [
      {id:'first', topic_name:'Markdown 示例', topic_description:description, topic_summary:'列表摘要'},
      {id:'second', topic_name:'只有摘要', topic_summary:'**摘要回退**'},
      {id:'third', topic_name:'正文为空'},
    ];
    const h = await harness(path => path.includes('/topics?') ? page('topic_detail_list', records) : entry('e'));
    await h.start();
    await h.click('#memory-spaces', '研发');
    assert.match(h.node('#memory-topics').textContent, /列表摘要/);
    assert.doesNotMatch(h.node('#memory-topics').textContent, /Current approach/);
    await h.click('#memory-topics', 'Markdown 示例');
    const summary = h.node('#memory-summary');
    assert.deepEqual(summary.querySelectorAll('strong').map(node => node.textContent), ['Current approach', 'Latest progress']);
    assert.equal(summary.querySelector('code')?.textContent, 'upstream/project-memory');
    assert.equal(summary.querySelector('p')?.querySelector('br')?.tagName, 'br');
    assert.deepEqual(summary.querySelector('ul')?.querySelectorAll('li').map(node => node.textContent), ['更新 Viewer', '详情']);
    assert.deepEqual(summary.querySelectorAll('a').map(node => node.getAttribute('href')), ['https://example.org']);
    assert.match(summary.textContent, /<img src=x onerror="test">/);
    assert.equal(summary.querySelector('img'), null);
    h.node('#close-memory').click();
    await h.click('#memory-topics', '只有摘要');
    assert.equal(summary.querySelector('strong')?.textContent, '摘要回退');
    h.node('#close-memory').click();
    await h.click('#memory-topics', '正文为空');
    assert.deepEqual(summary.children, []);
  });

  test('failed installation reads keep bindings usable with local retry and no global banners', async () => {
    const health = { apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0, capabilities: { fileIO:'stalled' } };
    const h = await harness(path => {
      if (path === '/api/bind') return [];
      if (path === '/api/adapters/installed') return Response.json({error:'unavailable'}, {status:500});
      throw new Error('Unexpected request ' + path);
    }, health);
    h.window.location.hash = '#projects';
    await h.start();
    assert.match(h.node('#project-list').textContent, /暂无绑定关系/);
    assert.match(h.node('#project-retry').textContent, /重试/);
    const html = await readFile(new URL('../viewer/index.html', import.meta.url), 'utf8');
    assert.doesNotMatch(html, /id="(?:runtime-warning|load-notice|notice)"/);
    health.capabilities.fileIO = 'ok';
    await h.check();
    assert.equal(h.node('#runtime-warning').textContent, '');
  });
  test('a project rename cannot strand a form whose installed adapters failed to load', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0, projectNamesRevision:1};
    const h = await harness(path => path === '/api/adapters/installed' && health.projectNamesRevision === 1
      ? Response.json({}, {status:500}) : [], health);
    h.window.location.hash = '#projects';
    await h.start();
    assert.equal(h.node('#project-form').inert,true);
    health.projectNamesRevision++;
    await h.check();
    assert.equal(h.node('#project-form').inert,false);
    assert.equal(h.node('#project-retry').textContent,'');
    h.requests.length = 0;
    health.projectNamesRevision++;
    await h.check();
    assert.equal(h.requests.filter(path => path === '/api/bind').length,1);
    assert.ok(!h.requests.includes('/api/adapters/installed'));
  });

  test('overview distinguishes receipt files from pending uploads on the existing heartbeat', async () => {
    const capabilities: {captureInbox?: {count:number; oldestAt?:number; sampledAt:number}} = {};
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0, capabilities};
    const h = await harness(path => path === '/api/overview'
      ? {counts:{active:0,sessions:0,pending:0},recent:[],projects:[],sessions:[]} : [], health);
    h.window.location.hash = '#overview';
    await h.start();
    const inbox = h.node('#capture-inbox');
    assert.match(inbox.textContent, /回执.*未知/);
    capabilities.captureInbox = {count:66, oldestAt:Date.now()-120_000, sampledAt:Date.now()};
    await h.check();
    assert.match(inbox.textContent, /66 个采集回执文件.*最早/);
    assert.match(h.node('#metrics').textContent, /待上传批次.*0/);
    capabilities.captureInbox = {count:0, sampledAt:Date.now()};
    await h.check();
    assert.match(inbox.textContent, /0 个采集回执文件/);
    assert.doesNotMatch(inbox.textContent, /最早/);
    assert.ok(!h.requests.some(path => path.includes('diagnostics')));
  });

  test('transient file and capture delays leave the local service status stable', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0, capabilities:{fileIO:'ok', capture:'degraded'}};
    const h = await harness(path => {
      if (path === '/api/overview') return {counts:{active:0,sessions:0,pending:0},recent:[],projects:[],sessions:[]};
      if (path === '/api/adapters/installed') return [];
      return {};
    }, health);
    h.window.location.hash = '#overview';
    await h.start();
    assert.equal(h.node('#local-status').textContent, '运行正常');
    health.capabilities.fileIO = 'stalled';
    await h.check();
    assert.equal(h.node('#local-status').textContent, '运行正常');
    health.capabilities.fileIO = 'ok';
    health.capabilities.capture = 'ok';
    await h.check();
    assert.equal(h.node('#runtime-warning').textContent, '');
    assert.equal(h.node('#local-status').textContent, '运行正常');
  });
  test('a manual refresh during an upgrade resumes silently on reconnection', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0, state:'ready'};
    const h = await harness(path => path === '/api/overview'
      ? {counts:{active:1,sessions:2,pending:0},recent:[],projects:[],sessions:[]} : [], health);
    h.window.location.hash = '#overview';
    await h.start();
    health.state = 'upgrading';
    await h.node('#refresh').click();
    assert.equal(h.node('#local-status').textContent,'本地服务连接失败');
    assert.equal(h.timers.length,1);
    health.state = 'ready';
    await h.timers[0]!();
    assert.equal(h.node('#local-status').textContent,'运行正常');
    assert.equal(h.node('#refresh-label').textContent,'刷新');
  });

  test('the existing health check refreshes an open session list only after a cleanup', async () => {
    const health = { apiVersion:LOCAL_API_VERSION,spaceAccessRevision:0,traceExpiryRevision:0 };
    const session = {id:'old',agentType:'deepseek-harness',title:'will expire',cwd:'/tmp/test',turnCount:1};
    const h = await harness(path => {
      if (path === '/api/session-index') return {sessions:health.traceExpiryRevision ? [] : [session],projects:[],bindings:[]};
      if (path.includes('/api/sessions/')) return {session,total:1,groups:[{traces:[{message:{role:'user',content:'body'}}]}]};
      return [];
    }, health);
    h.window.location.hash = '#sessions';
    await h.start();
    await new Promise(resolve => setImmediate(resolve));
    assert.match(h.node('#session-list').textContent,/will expire/);
    h.requests.length = 0;
    await h.check();
    assert.deepEqual(h.requests, ['/api/health']);
    h.requests.length = 0;
    health.traceExpiryRevision++;
    await h.check();
    assert.deepEqual(h.requests, ['/api/health', '/api/session-index']);
    assert.equal(h.node('#trace-session-count').textContent,'0 个会话');
    assert.doesNotMatch(h.node('#session-detail').textContent,/will expire|body/);
    await h.check();
    assert.equal(h.requests.filter(path => path === '/api/session-index').length,1);
  });

  test('a hidden tab suspends monitoring and foreground events share one local check', async () => {
    const h = await harness(() => []);
    await h.start();
    h.requests.length = 0;
    await h.monitor();
    assert.deepEqual(h.delays, [30000]);
    h.document.hidden = true;
    await h.events.visibilitychange!();
    assert.ok(h.cancelled.has(1));
    await h.monitor();
    await h.windowListeners.focus!();
    assert.deepEqual(h.requests, ['/api/health']);
    h.document.hidden = false;
    await Promise.all([h.events.visibilitychange!(), h.windowListeners.focus!()]);
    assert.deepEqual(h.requests, ['/api/health','/api/health']);
    assert.deepEqual(h.delays, [30000, 30000]);
  });
  test('refresh leaves prior authorized data in place and retries only the failed component', async () => {
    let fail = false, finish!: () => void;
    const h = await harness(async path => {
      if (path === '/api/adapters/installed') return [];
      assert.equal(path, '/api/bind');
      if (fail) {
        await new Promise<void>(resolve => { finish = resolve; });
        return Response.json({}, {status:500});
      }
      return [{agentType:'codex-cli',root:'/project',name:'Unchanged',spaceIds:['one']}];
    });
    h.window.location.hash = '#projects';
    await h.start();
    const list = h.node('#project-list');
    assert.match(list.textContent, /Unchanged/);
    fail = true;
    const reload = h.start();
    await new Promise(resolve => setImmediate(resolve));
    assert.match(list.textContent, /Unchanged/);
    finish();
    assert.equal(await reload, false);
    assert.match(list.textContent, /Unchanged/);
    fail = false;
    h.requests.length = 0;
    await h.click('#binding-retry','重试');
    assert.deepEqual(h.requests, ['/api/bind']);
    assert.equal(h.node('#binding-retry').textContent,'');
  });
  test('overview renders metrics before a slow configuration and does not allow stale writes', async () => {
    let finish!: (data: unknown) => void;
    const pending = new Promise<unknown>(resolve => { finish = resolve; });
    const h = await harness(path => {
      if (path === '/api/config') return pending;
      if (path === '/api/adapters/installed') return [];
      assert.equal(path, '/api/overview');
      return {counts:{active:4,sessions:6,pending:1},recent:[],projects:[],sessions:[]};
    });
    h.window.location.hash = '#overview';
    const start = h.start();
    await new Promise(resolve => setImmediate(resolve));
    try {
      assert.match(h.node('#metrics').textContent, /采集会话6/);
      assert.equal(h.node('#pause-overview').hidden, true);
    } finally { finish({paused:true}); await start; }
    assert.equal(h.node('#pause-overview').hidden, false);
  });
  test('page changes abort slow binding reads and late replies cannot repopulate another page', async () => {
    let finish!: (data: unknown) => void, signal!: AbortSignal;
    const h = await harness((path, options) => {
      if (path === '/api/bind') {
        signal = options.signal!;
        return new Promise(resolve => { finish = resolve; });
      }
      if (path === '/api/adapters/installed') return [];
      if (path === '/api/config') return {paused:true};
      assert.equal(path, '/api/overview');
      return { counts:{active:4,sessions:6,pending:1},recent:[],projects:[],sessions:[] };
    });
    h.window.location.hash = '#projects';
    const old = h.start();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(h.node('#projects').getAttribute('aria-busy'), 'true');
    assert.equal(h.timers.length, 0);
    h.window.location.hash = '#overview';
    await h.start();
    assert.ok(signal.aborted);
    finish([{name:'stale project',root:'/private',spaceIds:['a']}]);
    await old;
    assert.equal(h.node('#project-list').textContent, '');
    assert.equal(h.node('#overview').getAttribute('aria-busy'), 'false');
    assert.match(h.node('#metrics').textContent, /采集会话6/);
  });
  test('a revoked project is removed even when the replacement binding request fails', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0};
    const h = await harness(path => {
      if (path === '/api/adapters/installed') return Response.json({}, {status:500});
      assert.equal(path, '/api/bind');
      return health.spaceAccessRevision ? Response.json({}, {status:503})
        : [{ agentType:'codex-cli', root:'/private', name:'Old account', spaceIds:['a'] }];
    }, health);
    h.window.location.hash = '#projects';
    await h.start();
    assert.match(h.node('#project-list').textContent, /Old account/);
    health.spaceAccessRevision++;
    await h.check();
    assert.equal(h.node('#project-list').textContent, '');
    assert.match(h.node('#binding-retry').textContent, /重试/);
  });
  test('overview keeps three metrics and only recent sessions, with no review or diagnostic UI', async () => {
    const html = await readFile(new URL('../viewer/index.html', import.meta.url), 'utf8');
    assert.doesNotMatch(html, /diagnostic-|upload-reviews|attention-list|需关注批次|需处理事项/);
    const session = { id:'one', agentType:'codex-cli', projectId:'p1', title:'今日会话', turnCount:7, updatedAt:'2026-12-24T00:00:00Z' };
    const h = await harness(path => {
      if (path === '/api/config') return { connectionConfigured:true, paused:false };
      if (path === '/api/adapters/installed') return [];
      assert.equal(path, '/api/overview');
      return { counts:{active:2,sessions:1286,pending:3,failed:135,retrying:17,expired:15}, cloudDiagnosticCount:8,
        projects:[{id:'p1',name:'示例项目'}], sessions:[session,{...session,id:'two',title:'仅关联故障'}],
        recent:['one'], attention:[{sessionId:'two',error:'internal error'}] };
    });
    h.window.location.hash = '#overview';
    await h.start();
    const metrics = h.node('#metrics');
    assert.deepEqual(metrics.querySelectorAll('.number').map(n => n.textContent), ['2','1,286','3']);
    assert.doesNotMatch(metrics.textContent, /需关注|135/);
    assert.equal(h.node('#upload-status').textContent,'自动上传中');
    const recent = h.node('#recent-sessions');
    assert.match(recent.textContent, /今日会话.*ChatGPT.*示例项目.*7 轮/);
    assert.doesNotMatch(recent.textContent, /仅关联故障|internal error/);
    assert.equal(recent.querySelectorAll('button').length,1);
    assert.ok(!h.requests.some(path => /diagnostics|upload-reviews/.test(path)));
  });

  test('overview upload control follows saved pause state and is hidden on other pages', async () => {
    const changes: boolean[] = [];
    let paused = false;
    const h = await harness((path, options) => {
      if (path === '/api/config') {
        if (options.method === 'PUT') {
          const body = JSON.parse(String(options.body));
          assert.deepEqual(body, {paused:!paused});
          changes.push(body.paused); paused = body.paused;
        }
        return { connectionConfigured:true, paused };
      }
      if (path === '/api/overview') return {counts:{active:0,sessions:0,pending:0}, projects:[], sessions:[], recent:[]};
      return path.includes('/topics?') ? topics : [];
    });
    h.window.location.hash = '#overview';
    await h.start();
    const control = h.node('#pause-overview');
    assert.equal(h.node('#recent-sessions').textContent,'暂无会话');
    assert.equal(control.hidden,false);
    assert.equal(control.textContent,'暂停上传');
    await control.click();
    assert.equal(control.textContent,'恢复上传');
    assert.equal(h.node('#upload-status').textContent,'已暂停');
    await control.click();
    assert.deepEqual(changes,[true,false]);
    assert.equal(control.textContent,'暂停上传');
    h.window.location.hash = '#memories';
    await h.start();
    assert.equal(control.hidden,true);
  });

  const oneSpace = [{space_id:'s',space_name:'one',project_roots:[]}];
  test('a timed-out Topic read does not schedule a reconnect or restart the list', async () => {
    const h = await harness(() => { throw new DOMException('Timed out', 'TimeoutError'); }, undefined, oneSpace);
    await h.openAll();
    assert.equal(h.requests.filter(path => path.includes('/topics?')).length, 1);
    for (let i = 0; i < 6; i++) await h.check();
    assert.equal(h.requests.filter(path => path.includes('/topics?')).length, 1);
    assert.equal(h.timers.length, 0);
    assert.match(h.node('#all-memory-topic-pages').textContent, /重试/);
  });

  test('a partially loaded page retries the failed Space without dropping earlier rows', async () => {
    let fail = true;
    const h = await harness((path, options) => {
      assert.equal(new Headers(options.headers).get('If-Match'), '"scope-0"');
      if (path.includes('space_id=b') && fail) throw new DOMException('timeout', 'TimeoutError');
      return topics;
    });
    await h.openAll();
    assert.match(h.node('#all-memory-topics').textContent, /版本发布/);
    assert.equal(h.node('#all-memory-topic-count').textContent, '已加载 1 个 Topic');
    assert.doesNotMatch(h.node('#all-memory-topics').textContent, /上线通知/);
    assert.match(h.node('#all-memory-topic-pages').textContent, /重试/);
    fail = false;
    await h.click('#all-memory-topic-pages', '重试');
    assert.match(h.node('#all-memory-topics').textContent, /版本发布.*上线通知/);
    assert.equal(h.requests.filter(p => p.includes('space_id=space%2Fa')).length, 1);
    assert.equal(h.requests.filter(p => p.includes('space_id=b')).length, 2);
    assert.match(h.node('#all-memory-topic-count').textContent, /共 2 个 Topic/);
  });

  test('nine Spaces per click, including empty windows, and a partial page continues in place', async () => {
    const spaces = Array.from({length: 22}, (_, id) => ({...oneSpace[0]!, space_id: String(id)}));
    const h = await harness(path => {
      const id = Number(new URL(path,'http://viewer').searchParams.get('space_id'));
      return page('topic_detail_list', [9, 18].includes(id)
        ? Array.from({length: 6}, (_, i) => ({id: id + '-' + i, topic_name:'item-' + id + '-' + i})) : []);
    }, undefined, spaces);
    const reads = () => h.requests.filter(p => p.includes('/topics?'));
    await h.openAll();
    assert.equal(reads().length, 9);
    assert.equal(h.node('#all-memory-topic-count').textContent, '已加载 0 个 Topic');
    assert.doesNotMatch(h.node('#all-memory-topics').textContent, /暂无云端 Topic|正在读取/);
    await h.click('#all-memory-topic-pages','继续查找');
    assert.equal(reads().length, 18);
    assert.equal(h.node('#all-memory-topics').querySelectorAll('button').length, 6);
    await h.click('#all-memory-topic-pages','继续查找');
    assert.match(h.node('#all-memory-topics').textContent, /item-9-0.*item-18-3/);
    assert.equal(h.node('#all-memory-topics').querySelectorAll('button').length, 10);
    await h.click('#all-memory-topic-pages','下一页');
    assert.match(h.node('#all-memory-topics').textContent, /item-18-4.*item-18-5/);
    assert.equal(reads().length, new Set(reads()).size);
    assert.equal(reads().length, 22);
  });

  test('only user actions request further Topic pages, including after focus', async () => {
    const h = await harness(path => {
      const n = Number(new URL(path,'http://viewer').searchParams.get('page'));
      return page('topic_detail_list',Array.from({length:10},(_,i)=>({id:n+'-'+i})),n,30);
    },undefined,oneSpace);
    await h.openAll();
    await h.windowListeners.focus!();
    assert.equal(h.node('#all-memory-topic-count').textContent, '已加载 10 个 Topic');
    assert.equal(h.requests.filter(p=>p.includes('/topics?')).length, 1);
    await h.click('#all-memory-topic-pages','下一页');
    assert.equal(h.requests.filter(p=>p.includes('/topics?')).length, 2);
  });

  test('empty and non-empty Topic results expire after 60 seconds away and refresh bypasses both', async t => {
    t.mock.timers.enable({apis:['Date'], now: Date.now()});
    const h = await harness(path => path.endsWith('/spaces') ? {list:defaultSpaces}
      : path.includes('space_id=b') ? page('topic_detail_list',[]) : topics);
    const counts = () => [h.requests.filter(p=>p.endsWith('/spaces')).length,
      h.requests.filter(p=>p.includes('space_id=space%2Fa')).length, h.requests.filter(p=>p.includes('space_id=b')).length];
    const revisit = async (ms: number) => {
      await h.node('#memory-back').click();
      t.mock.timers.tick(ms);
      await h.node('#memory-all-spaces').click();
    };
    await h.openAll();
    await revisit(59_999);
    assert.deepEqual(counts(),[0,1,1]);
    await revisit(60_000);
    assert.deepEqual(counts(),[0,2,2]);
    await h.node('#refresh').click();
    assert.deepEqual(counts(),[1,3,3]);
  });

  test('single Space pages reuse validated results and refresh shows newly added Topics', async () => {
    let calls = 0;
    const h = await harness(path => path.endsWith('/spaces') ? {list:oneSpace} :
      page('topic_detail_list',[{id:'x',topic_name:'version-'+(++calls)}]),undefined,oneSpace);
    await h.start(); await h.click('#memory-spaces','one');
    await h.node('#memory-back').click(); await h.click('#memory-spaces','one');
    assert.equal(calls,1);
    await h.node('#refresh').click();
    assert.match(h.node('#memory-topics').textContent,/version-2/);
  });

  test('a scoped cache hit still checks the current binding and never reuses a revoked page', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0};
    const h = await harness(path => path.includes('/topics?') ?
      page('topic_detail_list', [{id:'x',topic_name:'visible-'+health.spaceAccessRevision}]) : {list:oneSpace},health,oneSpace);
    await h.start();
    await h.click('#memory-spaces','one');
    await h.node('#memory-back').click();
    health.spaceAccessRevision++;
    await h.click('#memory-spaces','one');
    assert.match(h.node('#memory-topics').textContent, /visible-1/);
    assert.equal(h.requests.filter(path=>path.includes('/topics?')).length,2);
  });

  test('a timed out page is not cached as an empty Space', async () => {
    let failed = false;
    const h = await harness(() => {
      if (!failed) { failed = true; throw new DOMException('timeout', 'TimeoutError'); }
      return page('topic_detail_list', [{id:'x',topic_name:'real topic'}]);
    },undefined,oneSpace);
    await h.openAll();
    await h.node('#memory-back').click();
    await h.openAll();
    assert.match(h.node('#all-memory-topics').textContent, /real topic/);
    assert.equal(h.requests.filter(path=>path.includes('/topics?')).length,2);
  });

  test('changed Space permission never restores prior cached rows', async () => {
    const health = {apiVersion:LOCAL_API_VERSION,spaceAccessRevision:0};
    const h = await harness(path => path.endsWith('/spaces') ? {list:oneSpace}
      : page('topic_detail_list',[{id:'x',topic_name:'account-'+health.spaceAccessRevision}]),health,oneSpace);
    await h.openAll();
    await h.node('#memory-back').click();
    health.spaceAccessRevision++;
    await h.openAll();
    assert.match(h.node('#all-memory-topics').textContent,/account-1/);
    assert.doesNotMatch(h.node('#all-memory-topics').textContent,/account-0/);
    assert.equal(h.requests.filter(p=>p.includes('/topics?')).length,2);
  });

  test('an exhausted empty tail stays on the last full page', async () => {
    const spaces = Array.from({length: 12}, (_, id) => ({...oneSpace[0]!, space_id: String(id)}));
    const h = await harness(path => page('topic_detail_list', path.includes('space_id=0&') ?
      Array.from({length:10}, (_, i) => ({id:String(i), topic_name:'record-' + i})) : []), undefined, spaces);
    await h.openAll();
    await new Promise(resolve => setImmediate(resolve));
    const reads = () => h.requests.filter(p => p.includes('/topics?'));
    assert.equal(reads().length, 3);
    assert.equal(h.node('#all-memory-topic-count').textContent, '已加载 10 个 Topic');
    await h.click('#all-memory-topic-pages', '继续查找');
    assert.equal(reads().length, 12);
    assert.match(h.node('#all-memory-topics').textContent, /record-9/);
    assert.match(h.node('#all-memory-topic-count').textContent, /共 10 个 Topic/);
    assert.equal(h.node('#all-memory-topic-pages').textContent, '');
  });

  test('a second page needs explicit demand and cached pages need a current scope', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0};
    const h = await harness(path => {
      const n = Number(new URL(path,'http://viewer').searchParams.get('page'));
      return page('topic_detail_list',Array.from({length:10},(_,i)=>({id:n+'-'+i,topic_name:'cached-'+n})),n,20);
    }, health, oneSpace);
    await h.openAll();
    await h.windowListeners.focus!();
    assert.equal(h.requests.filter(p => p.includes('/topics?')).length, 1);
    await h.click('#all-memory-topic-pages','下一页');
    assert.match(h.node('#all-memory-topics').textContent, /cached-2/);
    health.spaceAccessRevision++;
    await h.click('#all-memory-topic-pages','上一页');
    assert.doesNotMatch(h.node('#all-memory-topics').textContent, /cached/);
    assert.match(h.node('#all-memory-topic-pages').textContent, /重试/);
    assert.equal(h.requests.filter(p => p.includes('/topics?')).length, 2);
    assert.equal(h.node('#all-memory-topics').getAttribute('aria-busy'), 'false');
  });

  test('late account sync cannot clear a newer Agent selection, even when access changed', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0};
    let finish!: (data: unknown) => void, pending!: AbortSignal;
    const h = await harness((path, options) => {
      if (path !== '/api/memories/spaces') return topics;
      pending = options.signal!;
      return new Promise(resolve => { finish = resolve; });
    }, health);
    await h.openAll();
    const refresh = h.node('#refresh').click();
    const agent = h.node('#all-memory-agent');
    agent.value = 'codex';
    await agent.listeners.change!();
    const before = h.requests.length;
    health.spaceAccessRevision++;
    finish({list:[]});
    await refresh;
    assert.equal(h.requests.length, before, 'a stale response must not even start a health check');
    assert.equal(pending.aborted, true);
    await h.check();
    assert.equal(agent.value, 'codex');
    assert.match(h.requests.filter(p => p.includes('topic-scope')).at(-1)!, /agent=codex/);
  });

  test('an unrelated revocation preserves valid filters during a manual refresh', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0};
    const h = await harness(path => {
      if (path.endsWith('/spaces')) { health.spaceAccessRevision++; return {list:[]}; }
      return topics;
    }, health);
    await h.openAll();
    for (const [name,value] of [['agent','codex'],['project','p1']] as const) {
      const field = h.node('#all-memory-' + name);
      field.value = value;
      await field.listeners.change!();
    }
    const before = h.requests.length;
    await h.node('#refresh').click();
    assert.deepEqual(h.requests.slice(before).filter(p => p.includes('topic-scope')),
      ['/api/memories/topic-scope?agent=codex&project=p1']);
    assert.equal(h.node('#all-memory-project').value, 'p1');
    assert.equal(h.node('#all-memory-agent').value, 'codex');
  });

  test('a failed scope check discards the current page and blocks the cached destination', async () => {
    const h = await harness(path => {
      const n = Number(new URL(path,'http://viewer').searchParams.get('page'));
      return page('topic_detail_list', Array.from({length:10},(_,i)=>({id:n+'-'+i,topic_name:'cached-'+n})),n,20);
    }, undefined, oneSpace);
    await h.openAll();
    await h.click('#all-memory-topic-pages','下一页');
    assert.match(h.node('#all-memory-topics').textContent, /cached-2/);
    h.verify(() => new Response(null, {status:500}));
    await h.click('#all-memory-topic-pages','上一页');
    assert.doesNotMatch(h.node('#all-memory-topics').textContent, /cached/);
    assert.equal(h.node('#all-memory-topic-count').textContent, '');
    assert.match(h.node('#all-memory-topic-pages').textContent, /重试/);
    assert.equal(h.node('#all-memory-topics').getAttribute('aria-busy'), 'false');
    assert.equal(h.requests.filter(p => p.includes('/topics?')).length, 2);
  });

  for (const failure of ['timeout', 'unexpected 200']) {
    test('focus verification clears an open drawer and list on ' + failure, async () => {
      const h = await harness(path => path.includes('/topics?') ? topics : entry('private detail'));
      await h.openAll();
      await h.click('#all-memory-topics', '版本发布');
      h.verify(() => {
        if (failure === 'timeout') throw new DOMException('Timed out','TimeoutError');
        return Response.json({spaces:defaultSpaces});
      });
      await h.windowListeners.focus!();
      assert.equal(h.node('#memory-dialog').open, false);
      assert.equal(h.node('#memory-entries').textContent, '');
      assert.doesNotMatch(h.node('#all-memory-topics').textContent, /版本发布/);
      assert.equal(h.timers.length, 0);
    });
  }

  test('refresh drops the old list, coalesces double clicks and stops if verification fails', async () => {
    const h = await harness(path => {
      if (path.endsWith('/spaces')) throw new DOMException('timeout', 'TimeoutError');
      return topics;
    });
    await h.openAll();
    await Promise.all([h.node('#refresh').click(), h.node('#refresh').click()]);
    assert.equal(h.requests.filter(p => p.endsWith('/spaces')).length, 1);
    assert.doesNotMatch(h.node('#all-memory-topics').textContent, /版本发布/);
    assert.match(h.node('#all-memory-topic-pages').textContent, /重试/);
    assert.equal(h.node('#all-memory-topics').getAttribute('aria-busy'), 'false');
  });

  test('the monitor and reconnect timer resume a broken connection only once', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0, state:'ready'};
    let fail = true;
    const h = await harness(path => {
      if (path.includes('space_id=b') && fail) {
        health.state = 'upgrading';
        throw new TypeError('offline');
      }
      return topics;
    }, health);
    await h.openAll();
    assert.equal(h.timers.length, 1);
    fail = false;
    health.state = 'ready';
    await Promise.all([h.check(), h.timers[0]!()]);
    assert.equal(h.requests.filter(p => p.includes('space_id=space%2Fa')).length, 1);
    assert.equal(h.requests.filter(p => p.includes('space_id=b')).length, 2);
    assert.match(h.node('#all-memory-topics').textContent, /版本发布.*上线通知/);
  });

  test('a reconnect checks the inventory again and cannot restore a stale completed Topic list', async () => {
    const health = {apiVersion:LOCAL_API_VERSION,spaceAccessRevision:0,state:'ready'};
    let older = true;
    const h = await harness(() => older ? topics : page('topic_detail_list',[]),health);
    await h.openAll();
    health.state = 'upgrading';
    await h.check();
    assert.equal(h.node('#memories').inert,true);
    older = false;
    health.state = 'ready';
    h.requests.length = 0;
    await h.check();
    assert.ok(h.requests.includes('/api/memories/spaces?cached=1'));
    assert.doesNotMatch(h.node('#all-memory-topics').textContent,/版本发布/);
    assert.equal(h.node('#memories').inert,false);
  });

  test('a rejected manual access check hides a single Space and offers a local retry', async () => {
    const h = await harness(path => path.endsWith('/spaces') ? Response.json({}, {status:403}) : topics);
    await h.start();
    await h.click('#memory-spaces','研发');
    await h.node('#refresh').click();
    assert.doesNotMatch(h.node('#memory-topics').textContent,/版本发布/);
    assert.match(h.node('#memory-spaces').textContent,/重试/);
  });

  test('revocation from a speculative request clears the view without waiting for an earlier Space', async () => {
    let cancelled = false;
    const h = await harness((path, options) => {
      if (path.includes('space_id=b')) return Response.json({error:'revoked'}, {status:412});
      return new Promise((_resolve, reject) => {
        options.signal!.addEventListener('abort', () => {
          cancelled = true;
          reject(options.signal!.reason);
        });
      });
    });
    await h.openAll();
    assert.ok(cancelled);
    assert.match(h.node('#all-memory-topic-pages').textContent, /重试/);
    assert.equal(h.node('#all-memory-topics').getAttribute('aria-busy'), 'false');
    assert.equal(h.timers.length, 0);
  });

  test('the all-Spaces action opens the cross-Space list and returns to the Space cards', async () => {
    const h = await harness(() => topics);
    await h.openAll();
    assert.ok(h.requests.some(path => path.startsWith('/api/memories/topics?')));
    assert.equal(h.node('#memory-space-view').hidden, true);
    assert.equal(h.node('#memory-all-view').hidden, false);
    assert.equal(h.node('#memory-single-view').hidden, true);
    await h.node('#memory-back').click();
    assert.equal(h.node('#memory-space-view').hidden, false);
    assert.match(h.node('#memory-spaces').textContent, /研发/);
  });

  test('returning to the last empty all-Spaces query reuses confirmed pages and a manual refresh bypasses them', async () => {
    const spaces = Array.from({length: 90}, (_, id) => ({...oneSpace[0]!, space_id: String(id)}));
    const h = await harness(path => path.endsWith('/spaces') ? {list:spaces} : page('topic_detail_list', []), undefined, spaces);
    const count = () => h.requests.filter(path => path.includes('/topics?')).length;
    await h.openAll();
    assert.equal(count(),9);
    for (let i=1; i<10; i++) await h.click('#all-memory-topic-pages','继续查找');
    assert.equal(count(),90);
    await h.node('#memory-back').click();
    await h.node('#memory-all-spaces').click();
    assert.equal(count(),90);
    assert.match(h.node('#all-memory-topics').textContent,/暂无云端 Topic/);
    await h.node('#refresh').click();
    assert.equal(count(),99);
    for (let i=1; i<10; i++) await h.click('#all-memory-topic-pages','继续查找');
    assert.equal(count(),180);
  });

  test('single-Space pages reuse valid reads only, never past their expiry or after a scope change', async t => {
    t.mock.timers.enable({apis:['Date'],now:Date.now()});
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0};
    const h = await harness(() => topics,health);
    await h.start();
    const count = () => h.requests.filter(path => path.includes('/topics?')).length;
    const read = () => h.click('#memory-spaces','研发');
    await read();
    await h.node('#memory-back').click();
    t.mock.timers.tick(59999);
    await read();
    assert.equal(count(),1);
    await h.node('#memory-back').click();
    t.mock.timers.tick(60000);
    await read();
    assert.equal(count(),2);
    await h.node('#memory-back').click();
    health.spaceAccessRevision++;
    await read();
    assert.equal(count(),3);
    health.spaceAccessRevision++;
    await h.windowListeners.focus!();
    assert.doesNotMatch(h.node('#memory-topics').textContent,/版本发布/);
  });

  for (const conflict of ['duplicate','total','reordered']) {
    test('single Space rejects conflicting pages and starts fresh on retry: ' + conflict, async () => {
      const h = await harness(path => {
        const params = new URL(path,'http://viewer').searchParams;
        const current = Number(params.get('page')), size = Number(params.get('size'));
        const total = current === 2 && conflict === 'total' ? 12 : 13;
        const rows = Array.from({length:total}, (_,i) => ({id:String(i),topic_name:'row-' + i}));
        if (conflict === 'duplicate') rows[12] = rows[0]!;
        if (size === 50) rows.reverse();
        return {...page('topic_detail_list',rows.slice((current-1)*size,current*size),current,total),size,pages:Math.ceil(total/size)};
      });
      await h.start();
      await h.click('#memory-spaces','研发');
      if (conflict === 'reordered') {
        const search = h.node('#memory-topic-search');
        search.value = 'row';
        search.listeners.input!({currentTarget:search});
        await h.timers.at(-1)!();
      } else await h.click('#memory-topic-pages','下一页');
      assert.equal(h.node('#memory-topics').textContent,'');
      assert.match(h.node('#memory-topic-pages').textContent,/重试/);
      await h.click('#memory-topic-pages','重试');
      assert.equal(h.requests.filter(p=>p.includes('page=1')).length,conflict === 'reordered' ? 3 : 2);
      assert.match(h.node('#memory-topics').textContent,/row-/);
    });
  }

  test('a failed single-Space read is not empty and has an inline retry', async () => {
    let failed = true;
    const h = await harness(() => {
      if (failed) throw new DOMException('Timed out','TimeoutError');
      return topics;
    });
    await h.start();
    await h.click('#memory-spaces','研发');
    assert.doesNotMatch(h.node('#memory-topics').textContent, /暂无云端|正在读取/);
    failed = false;
    await h.click('#memory-topic-pages','重试');
    assert.match(h.node('#memory-topics').textContent,/版本发布/);
  });

  test('leaving and returning through another page restores the last all-Topic page without another cloud read', async () => {
    const h = await harness(path => {
      if (path === '/api/overview') return {counts:{active:0,sessions:0,pending:0},projects:[],sessions:[],recent:[]};
      if (!path.includes('/topics?')) return [];
      const n = Number(new URL(path,'http://viewer').searchParams.get('page'));
      return page('topic_detail_list', Array.from({length:10},(_,i)=>({id:n+'-'+i,topic_name:'page-'+n})),n,20);
    },undefined,oneSpace);
    await h.openAll();
    await h.click('#all-memory-topic-pages','下一页');
    h.window.location.hash='#overview';
    await h.start();
    h.window.location.hash='#memories';
    await h.start();
    assert.match(h.node('#all-memory-topics').textContent,/page-2/);
    assert.ok(h.requests.slice(h.requests.indexOf('/api/overview')).includes('/api/memories/spaces?cached=1'));
    assert.equal(h.requests.filter(path => path.includes('/topics?')).length,2);
  });

  test('single Space keeps the last page during refresh, and cancels unfinished reads on exit', async () => {
    let wait = false, resolve!: (body: unknown)=>void, signal!: AbortSignal;
    const h = await harness((path,options) => {
      if (path.endsWith('/spaces')) return {list:defaultSpaces};
      if (!wait) return topics;
      signal = options.signal!;
      return new Promise(done => { resolve = done; });
    });
    await h.start();
    await h.click('#memory-spaces','研发');
    wait = true;
    const pending = h.node('#refresh').click();
    await new Promise(done => setImmediate(done));
    assert.match(h.node('#memory-topics').textContent,/版本发布/);
    await h.node('#memory-back').click();
    assert.equal(signal.aborted,true);
    resolve(page('topic_detail_list',[{id:'late',topic_name:'late'}]));
    await pending;
    assert.doesNotMatch(h.node('#memory-topics').textContent,/late/);
  });

  test('clearing a debounced search cancels its obsolete index scan without requesting the first page again', async () => {
    let signal!: AbortSignal;
    const h = await harness((path,options) => {
      if (!path.includes('size=50')) return topics;
      signal = options.signal!;
      return new Promise((_resolve,reject) => signal.addEventListener('abort',() => reject(signal.reason)));
    });
    await h.start();
    await h.click('#memory-spaces','研发');
    const search = h.node('#memory-topic-search');
    const type = (value:string) => {
      search.value = value;
      search.listeners.input!({currentTarget:search});
    };
    type('r'); type('re');
    assert.equal(h.requests.filter(path=>path.includes('size=50')).length,0);
    assert.ok(h.cancelled.has(h.timers.length - 1));
    const pending = h.timers.at(-1)!();
    await new Promise(done => setImmediate(done));
    type('');
    assert.equal(signal.aborted,true);
    await Promise.all([pending,h.timers.at(-1)!()]);
    assert.match(h.node('#memory-topics').textContent,/版本发布/);
    assert.equal(h.requests.filter(path=>path.includes('size=12')).length,1);
  });

  test('a failed Topic reload keeps the last verified page with a local retry', async () => {
    let fail = false;
    const h = await harness(path => {
      if (path.endsWith('/spaces')) return {list:defaultSpaces};
      if (fail) throw new DOMException('Timed out','TimeoutError');
      return topics;
    });
    await h.openAll();
    fail = true;
    await h.node('#refresh').click();
    assert.match(h.node('#all-memory-topics').textContent,/版本发布/);
    assert.match(h.node('#all-memory-topic-pages').textContent,/重试/);
    fail = false;
    await h.click('#all-memory-topic-pages','重试');
    assert.match(h.node('#all-memory-topics').textContent,/版本发布.*上线通知/);
  });

  test('leaving the cross-Space list cancels pending reads before opening a single Space', async () => {
    let finish!: (body: unknown) => void, signal!: AbortSignal;
    const h = await harness((path, options) => {
      assert.ok(new Headers(options.headers).has('If-Match'));
      if (path.includes('size=12')) return topics;
      signal = options.signal!;
      return new Promise(resolve => { finish = resolve; });
    }, undefined, defaultSpaces.slice(0, 1));
    await h.start();
    const pending = h.node('#memory-all-spaces').click();
    await new Promise(resolve => setImmediate(resolve));
    await h.node('#memory-back').click();
    assert.equal(signal.aborted, true);
    await h.click('#memory-spaces', '研发');
    finish(page('topic_detail_list', [{id:'old', topic_name:'过期的跨空间结果'}]));
    await pending;
    assert.equal(h.node('#memory-all-view').hidden, true);
    assert.equal(h.node('#memory-single-view').hidden, false);
    assert.match(h.node('#memory-topics').textContent, /版本发布/);
    assert.doesNotMatch(h.node('#memory-topics').textContent, /过期的跨空间结果/);
  });

  test('space cells span all rows in their page group, list uses only topic_summary, and the drawer shows topic dates and ID', async () => {
    const records = [{id:'a1',space_id:'a',space_name:'共享名称',project_roots:['/p'],topic_name:'第一项',topic_summary:'真正摘要',topic_description:'详细描述',create_time:'2026-12-09T12:00:00Z'},
      {id:'b1',space_id:'b',space_name:'共享名称',topic_name:'第二个空间',topic_summary:'其他摘要'},
      {id:'a2',space_id:'a',space_name:'共享名称',topic_name:'第二项',topic_description:'不得用作摘要'}];
    const h = await harness(path => path.includes('/topics?') ? page('topic_detail_list',
      records.filter(row => row.space_id === new URL(path,'http://viewer').searchParams.get('space_id'))) : entry('e'),
      undefined, records.slice(0,2).map(({space_id,space_name,project_roots = []}) => ({space_id,space_name,project_roots})));
    await h.openAll();
    const rows = h.node('#all-memory-topics').children;
    assert.deepEqual(rows.map(row => row.children.length), [3,2,3]);
    assert.equal(rows[0]!.children[0]!.getAttribute('rowspan'), '2');
    assert.equal(rows[0]!.children[2]!.textContent,'真正摘要');
    assert.equal(rows[1]!.children[1]!.textContent,'—');
    await h.click('#all-memory-topics','第一项');
    assert.equal(h.node('#memory-topic-id').textContent,'a1');
    assert.match(h.node('#memory-created').textContent,/2026/);
    assert.equal(h.node('#memory-updated').textContent,'—');
  });

  test('agent narrows projects and resets the list, Shanghai date filters reach cloud pagination and survive refresh', async () => {
    const h = await harness(path => {
      if (path.endsWith('/spaces')) return {list:oneSpace};
      const n = Number(new URL(path,'http://viewer').searchParams.get('page'));
      return page('topic_detail_list',Array.from({length:n === 3 ? 5 : 10},(_,i)=>({id:n+'-'+i,topic_name:path})),n,25);
    }, undefined, oneSpace);
    const change = (id: string, value: string) => { const field=h.node(id); field.value=value; return field.listeners.change!({target:field}); };
    const params = () => new URL(h.requests.filter(path=>path.includes('topics?') && path.includes('page=1')).at(-1)!, 'http://viewer').searchParams;
    await h.openAll(); await h.click('#all-memory-topic-pages','下一页');
    assert.match(h.node('#all-memory-agent').textContent,/ChatGPT/);
    await change('#all-memory-agent','codex');
    assert.equal(params().get('page'),'1'); assert.equal(params().get('agent'),'codex');
    assert.deepEqual(h.node('#all-memory-project').children.map(node=>node.value),['','p1']);
    await change('#all-memory-project','p1'); assert.equal(params().get('project'),'p1');
    await change('#memory-time','week');
    const today = new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date());
    assert.equal(params().get('to'), today);
    assert.equal(Date.parse(today)-Date.parse(params().get('from')!), 6*86400000);
    assert.equal(h.queryAt(Date.parse('2026-12-09T16:01:00Z')).to, '2026-12-10');
    assert.equal(h.queryAt(Date.parse('2026-12-09T15:59:00Z')).from, '2026-12-03');
    await change('#memory-time','custom');
    h.node('#memory-from').value='2026-01-02'; h.node('#memory-to').value='2026-01-01';
    const before=h.requests.length; await h.node('#memory-date-apply').click();
    assert.equal(before,h.requests.length);
    h.node('#memory-to').value='2026-01-11'; await h.node('#memory-date-apply').click();
    await h.node('#refresh').click(); assert.equal(params().get('from'),'2026-01-02'); assert.equal(params().get('to'),'2026-01-11');
    assert.equal(params().get('agent'),'codex'); assert.equal(params().get('project'),'p1');
    await change('#all-memory-agent','claude'); assert.equal(params().has('project'),false);
  });
  test('a slow page for the previous agent cannot replace the current filter results', async () => {
    let finish!: (body: unknown) => void;
    const h = await harness(path => path.includes('agent=codex') ? new Promise(resolve => {finish = resolve;}) :
      page('topic_detail_list',[{id:'current',space_id:'s',topic_name:path}]), undefined, oneSpace);
    await h.openAll();
    const agent=h.node('#all-memory-agent');
    agent.value='codex'; const slow=agent.listeners.change!({target:agent});
    await new Promise(resolve => setImmediate(resolve));
    agent.value='claude'; await agent.listeners.change!({target:agent});
    finish(page('topic_detail_list',[{id:'stale',space_id:'s',topic_name:'旧筛选已过期'}])); await slow;
    assert.match(h.node('#all-memory-topics').textContent,/agent=claude/);
    assert.doesNotMatch(h.node('#all-memory-topics').textContent,/旧筛选已过期/);
  });
  test('in the cross-Space list a manual refresh keeps the current Topic readable when a different Space was revoked', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0};
    const h = await harness(path => {
      if (path === '/api/memories/spaces') { health.spaceAccessRevision++; return { list: [] }; }
      if (path.startsWith('/api/memories/access?')) {
        const query = new URL(path,'http://localhost').searchParams;
        assert.equal(query.get('space_id'),'space/a');
        assert.equal(query.get('since'),'0');
        return {current:true};
      }
      return path.includes('/topics?') ? topics : entry('current-' + health.spaceAccessRevision);
    },health);
    await h.openAll(); await h.click('#all-memory-topics','版本发布');
    await h.node('#refresh-memory-entries').click();
    assert.equal(h.node('#memory-dialog').open,true);
    assert.match(h.node('#memory-entries').textContent,/current-1/);
  });

  test('in the cross-Space list manual access refresh closes a revoked Topic and discards a late detail response', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0};
    let finish!: (body: unknown) => void;
    const h = await harness(path => {
      if (path === '/api/memories/spaces') { health.spaceAccessRevision++; return { list: [] }; }
      if (path.startsWith('/api/memories/access?')) return { current:false };
      if (path.includes('/topics?')) return health.spaceAccessRevision ? page('topic_detail_list',[]) : topics;
      return new Promise(resolve => { finish = resolve; });
    },health);
    await h.openAll();
    const pending = h.click('#all-memory-topics','版本发布');
    await h.node('#refresh-memory-entries').click();
    finish(entry('已撤权的内容')); await pending;
    assert.equal(h.node('#memory-dialog').open, false);
    assert.doesNotMatch(h.node('#all-memory-topics').textContent,/版本发布/);
    assert.equal(h.node('#memory-summary').textContent,'');
    assert.doesNotMatch(h.node('#memory-entries').textContent,/已撤权的内容/);
    assert.equal(h.requests.filter(path => path === '/api/memories/spaces').length,1);
    assert.equal(h.requests.filter(path => path === '/api/memories/spaces?cached=1').length,2);
  });

  test('Viewer loads the Space cards before requesting Topics', async () => {
    const h = await harness(() => topics, undefined, [...defaultSpaces, { space_id: 'empty', space_name: '空空间', project_roots: [] }]);
    await h.start();
    assert.equal(h.requests.some(path => path.startsWith('/api/memories/topics?')), false);
    assert.match(h.node('#memory-spaces').textContent, /研发/);
    assert.match(h.node('#memory-spaces').textContent, /空空间/);
  });
  test('Space cards open scoped Topic cards and the Topic drawer shows dates and ID', async () => {
    const records = [{id:'a1',topic_name:'第一项',topic_summary:'真正摘要',topic_description:'详细描述',create_time:'2026-12-09T12:00:00Z'},
      {id:'a2',topic_name:'第二项',topic_description:'不得用作摘要'}];
    const h = await harness(path => path.includes('/topics?') ? page('topic_detail_list',records) : entry('e'));
    await h.start();
    await h.click('#memory-spaces','研发');
    assert.equal(new URL(h.requests.at(-1)!, 'http://viewer').searchParams.get('space_id'), 'space/a');
    assert.equal(h.node('#memory-space-view').hidden, true);
    assert.equal(h.node('#memory-space-title').textContent, '研发');
    const cards = h.node('#memory-topics').children;
    assert.deepEqual(cards.map(card => card.tagName), ['button', 'button']);
    assert.match(cards[0]!.textContent, /真正摘要/);
    assert.doesNotMatch(cards[1]!.textContent, /不得用作摘要/);
    await h.click('#memory-topics','第一项');
    assert.equal(new URL(h.requests.at(-1)!, 'http://viewer').searchParams.get('space_id'), 'space/a');
    assert.equal(h.node('#memory-topic-id').textContent,'a1');
    assert.match(h.node('#memory-created').textContent,/2026/);
    assert.equal(h.node('#memory-updated').textContent,'—');
  });

  test('Topic title search scans the selected Space, updates on input and paginates the matches', async () => {
    const records = Array.from({length: 66}, (_, i) => ({
      id: String(i), topic_name: i >= 52 ? `Release ${i}` : `Topic ${i}`,
      topic_summary: i === 0 ? 'Release in the summary only' : '',
    }));
    const h = await harness(path => {
      if (path.endsWith('/spaces')) return {list:defaultSpaces};
      const params = new URL(path, 'http://viewer').searchParams;
      const current = Number(params.get('page')), size = Number(params.get('size'));
      return { ...page('topic_detail_list', records.slice((current - 1) * size, current * size), current, records.length),
        size, pages: Math.ceil(records.length / size) };
    });
    const change = (id: string, value: string) => { const field=h.node(id); field.value=value; return field.listeners.change!({target:field}); };
    const search = h.node('#memory-topic-search');
    const type = async (value: string, isComposing = false) => {
      search.value = value;
      const count = h.timers.length;
      await search.listeners.input!({currentTarget:search, isComposing});
      if (isComposing || h.timers.length === count) return;
      assert.equal(h.delays.at(-1),300);
      await h.timers.at(-1)!();
    };
    const topicRequests = () => h.requests.filter(path => path.includes('topics?')).map(path => new URL(path, 'http://viewer').searchParams);
    const cards = () => h.node('#memory-topics');
    await h.start();
    assert.match(h.node('#memory-agent').textContent,/ChatGPT/);
    await change('#memory-agent','codex');
    assert.doesNotMatch(h.node('#memory-spaces').textContent,/运营/);
    assert.deepEqual(h.node('#memory-project').children.map(node=>node.value),['','p1']);
    const projectOption = h.node('#memory-project').children[1]!;
    assert.equal(projectOption.getAttribute('data-option-name'), '工程');
    assert.equal(projectOption.getAttribute('data-option-detail'), '/dev/one');
    await change('#memory-project','p1');
    await h.click('#memory-spaces','研发');
    assert.equal(topicRequests().at(-1)!.get('size'), '12');
    assert.equal(cards().children.length, 12);
    await h.click('#memory-topic-pages','下一页');
    assert.equal(topicRequests().at(-1)!.get('page'), '2');
    assert.match(cards().children[0]!.textContent, /Topic 12/);

    await type('  reLEase  ');
    assert.equal(h.node('#memory-topic-count').textContent, '共 14 个 Topic');
    assert.equal(cards().children.length, 12);
    assert.match(cards().children[0]!.textContent, /Release 52/);
    const indexRequests = topicRequests().slice(2);
    assert.deepEqual(indexRequests.map(params => params.get('page')), ['1','2']);
    for (const params of indexRequests) {
      assert.equal(params.get('space_id'), 'space/a');
      assert.equal(params.get('agent'), 'codex');
      assert.equal(params.get('project'), 'p1');
    }
    await h.click('#memory-topic-pages','下一页');
    assert.equal(cards().children.length, 2);
    assert.match(cards().children[0]!.textContent, /Release 64/);
    await type('Release 5');
    assert.equal(h.node('#memory-topic-count').textContent, '共 8 个 Topic');
    assert.equal(topicRequests().length, 4);
    await type('typing', true);
    assert.equal(h.node('#memory-topic-count').textContent, '共 8 个 Topic');
    search.value = '不存在';
    await search.listeners.compositionend!({currentTarget:search});
    await h.timers.at(-1)!();
    assert.match(cards().textContent, /没有匹配的 Topic/);
    await type('');
    assert.equal(topicRequests().length, 4, 'clearing the search reuses the first page');
    assert.match(cards().children[0]!.textContent, /Topic 0/);

    await type('Release 5');
    await h.node('#refresh').click();
    assert.deepEqual(topicRequests().slice(-2).map(params => params.get('page')), ['1','2']);
    assert.equal(h.node('#memory-topic-count').textContent, '共 8 个 Topic');
    await h.node('#memory-back').click();
    assert.equal(h.node('#memory-space-view').hidden, false);
    await change('#memory-agent','claude');
    await h.click('#memory-spaces','运营');
    assert.equal(search.value, '');
    assert.equal(topicRequests().at(-1)!.get('space_id'), 'b');
    assert.equal(topicRequests().at(-1)!.has('project'), false);
    assert.match(cards().children[0]!.textContent, /Topic 0/);
  });
  test('a slow Topic page cannot replace cards from another Space', async () => {
    let finish!: (body: unknown) => void;
    const h = await harness(path => path.includes('space_id=space%2Fa') ? new Promise(resolve => {finish = resolve;}) :
      page('topic_detail_list',[{id:'current',space_id:'s',topic_name:path}]));
    await h.start();
    const slow = h.click('#memory-spaces','研发');
    await new Promise(resolve => setImmediate(resolve));
    await h.node('#memory-back').click();
    await h.click('#memory-spaces','运营');
    finish(page('topic_detail_list',[{id:'stale',topic_name:'来自其他 Space 的 Topic'}])); await slow;
    assert.match(h.node('#memory-topics').textContent,/space_id=b/);
    assert.doesNotMatch(h.node('#memory-topics').textContent,/来自其他 Space/);
  });
  test('tabs retain independent pages, late responses cannot overwrite the active tab, and a failed refresh preserves records', async () => {
    let fail = false, slow = false, finish: (body: unknown) => void = () => {};
    const h = await harness(path => {
      if (fail) throw new Error('云端暂不可用');
      if (path.includes('/topics?')) return topics;
      if (slow && path.includes('type=experience')) return new Promise(resolve => {finish = resolve;});
      return page('entry_detail_list', [{id: 'e', content: path}], path.includes('page=2') ? 2 : 1, 14);
    });
    await h.start(); await h.click('#memory-spaces', '研发'); await h.click('#memory-topics', '版本发布');
    await h.click('#memory-entry-pages', '下一页');
    assert.match(h.node('#memory-entries').textContent, /page=2/);
    slow = true;
    const pending = h.click('#memory-types', '经验');
    assert.equal(h.node('#memory-entries').getAttribute('aria-busy'), 'true');
    assert.equal(h.node('#memory-entries').textContent, '');
    await h.click('#memory-types', '时间线');
    finish(entry('陈旧响应')); await pending;
    assert.match(h.node('#memory-entries').textContent, /type=timeline/);
    await h.click('#memory-types', '决策');
    assert.match(h.node('#memory-entries').textContent, /page=2/);
    fail = true; await h.node('#refresh-memory-entries').click();
    assert.match(h.node('#memory-entries').textContent, /page=2/);
    assert.match(h.node('#memory-detail-notice').textContent, /云端暂不可用/);
  });

  test('a manual refresh keeps the current Topic readable when a different Space was revoked', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0};
    const h = await harness(path => {
      if (path === '/api/memories/spaces') {
        health.spaceAccessRevision++;
        return {list:defaultSpaces.slice(0, 1)};
      }
      if (path.startsWith('/api/memories/access?')) {
        const query = new URL(path,'http://localhost').searchParams;
        assert.equal(query.get('space_id'),'space/a');
        assert.equal(query.get('since'),'0');
        return {current:true};
      }
      return path.includes('/topics?') ? topics : entry('current-' + health.spaceAccessRevision);
    }, health);
    await h.start(); await h.click('#memory-spaces','研发'); await h.click('#memory-topics','版本发布');
    await h.node('#refresh-memory-entries').click();
    assert.equal(h.node('#memory-dialog').open,true);
    assert.match(h.node('#memory-entries').textContent,/current-1/);
  });

  test('manual access refresh closes a revoked Topic and discards a late detail response', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0};
    let finish!: (body: unknown) => void;
    const h = await harness(path => {
      if (path === '/api/memories/spaces') {
        health.spaceAccessRevision++;
        return {list:defaultSpaces.slice(1)};
      }
      if (path.startsWith('/api/memories/access?')) return { current:false };
      if (path.includes('/topics?')) return health.spaceAccessRevision ? page('topic_detail_list',[]) : topics;
      return new Promise(resolve => { finish = resolve; });
    }, health);
    await h.start(); await h.click('#memory-spaces','研发');
    const pending = h.click('#memory-topics','版本发布');
    await h.node('#refresh-memory-entries').click();
    finish(entry('已撤权的内容')); await pending;
    assert.equal(h.node('#memory-dialog').open, false);
    assert.doesNotMatch(h.node('#memory-topics').textContent,/版本发布/);
    assert.equal(h.node('#memory-summary').textContent,'');
    assert.doesNotMatch(h.node('#memory-entries').textContent,/已撤权的内容/);
    assert.equal(h.requests.filter(path => path.startsWith('/api/memories/spaces')).length,2);
  });

  test('closing the topic cancels pending results arriving for that dialog instance', async () => {
    let finish: (body: unknown) => void = () => {};
    const sameSpaceTopics = page('topic_detail_list', topicRows.map(row => ({...row, space_id:'space/a', space_name:'研发'})));
    const h = await harness(path => path.includes('/topics?') ? sameSpaceTopics :
      path.includes('topic_id=topic_1') ? new Promise(resolve => {finish = resolve;}) : entry('新话题内容'));
    await h.start(); await h.click('#memory-spaces', '研发');
    const pending = h.click('#memory-topics', '版本发布');
    h.node('#close-memory').click();
    await h.click('#memory-topics', '上线通知');
    finish(entry('过期话题内容')); await pending;
    assert.equal(h.node('#memory-entry-title').textContent,'上线通知');
    assert.match(h.node('#memory-entries').textContent, /新话题内容/);
    assert.doesNotMatch(h.node('#memory-entries').textContent, /过期话题内容/);
  });

  test('clicking the Topic drawer backdrop closes it and returns focus to the card', async () => {
    const h = await harness(path => path.includes('/topics?') ? topics : entry('当前话题内容'));
    await h.start(); await h.click('#memory-spaces', '研发');
    const card = h.node('#memory-topics').querySelector('button')!;
    await card.click();
    const dialog = Object.assign(h.node('#memory-dialog'), {
      getBoundingClientRect: () => ({ left: 400, top: 0, right: 1000, bottom: 800 }),
    });
    const inside = { target: dialog, clientX: 500, clientY: 200, button: 0, isPrimary: true, detail: 1 };
    const outside = { ...inside, clientX: 100 };
    dialog.listeners.pointerdown!(inside);
    dialog.listeners.click!(inside);
    assert.equal(dialog.open, true);
    dialog.listeners.pointerdown!(inside);
    dialog.listeners.click!(outside);
    assert.equal(dialog.open, true);
    dialog.listeners.pointerdown!(outside);
    dialog.listeners.click!(outside);
    assert.equal(dialog.open, false);
    assert.equal(card.focused, true);
  });

  test('topic details preserve decision evidence, historical changes, conflicts and their distinct authors', async () => {
    const decision = {id:'dec-17',content:'采用离线模式',time:'2026-01-01T00:00:00Z',user_ids:['current-user'],
      user_labels:{'current-user':'名字 <svg/onload=alert(1)>'},
      source:{quote:'<script>alert("current")</script>',message_id:'message-now',conversation_id:'conversation-now'},
      history:[{content:'之前使用联网模式',time:'legacy-time',user_ids:['old-user'],reason:'移动网络不稳定',
        source:{quote:'旧引文',message_id:'message-old'},change_source:{quote:'修改依据',conversation_id:'conversation-change'}}],
      conflicts:[{content:'需要实时同步', time:'conflict-time',user_ids:['conflict-user'],source:{quote:'冲突引文'}}]};
    const h = await harness(path => path.includes('/topics?') ? topics : page('entry_detail_list',[decision]));
    await h.start(); await h.click('#memory-spaces','研发'); await h.click('#memory-topics','版本发布');
    const list = h.node('#memory-entries');
    for (const value of ['dec-17','采用离线模式','current-user','名字 <svg/onload=alert(1)>','<script>alert("current")</script>',
      'message-now','conversation-now','之前使用联网模式','legacy-time','old-user','移动网络不稳定','旧引文','message-old',
      '修改依据','conversation-change','需要实时同步','conflict-time','conflict-user','冲突引文']) assert.ok(list.textContent.includes(value), value);
    for (const label of ['决策历史','冲突记录','原始来源','变更来源']) assert.ok(list.querySelectorAll('summary').some(node => node.textContent.includes(label)),label);
    assert.deepEqual(list.querySelectorAll('svg,script,img'), []);
  });

  test('experience details show structured fields and numbered steps with a plain-text fallback', async () => {
    const records = [
      { id: 'xp-1', content: '结构化字段的重复正文', time: '2026-01-01T00:00:00Z', extra: { exp_status: 'verified', card: {
        task_intent: '判断接入状态', problem: '状态标签含义不清', technical_context: '同一页面展示多个状态',
        failed_shape: '只根据文案判断', principle: '1. 找到数据来源\n2、检查后端判断', validation: '回归测试通过', anchors: ['viewer/app.js'],
      }, sources: [{ quote: '来源原文' }] } },
      { id: 'xp-2', task_intent: '兼容早期字段', apply_conditions: '已有接入配置', apply_steps: ['打开 Viewer', '检查接入状态'] },
      { id: 'xp-3', content: '旧记录只有一段正文' },
    ];
    const h = await harness(path => path.includes('/topics?') ? topics : page('entry_detail_list', records));
    await h.start(); await h.click('#memory-spaces','研发'); await h.click('#memory-topics','版本发布');
    await h.click('#memory-types','经验');
    const [structured, legacyFields, plain] = h.node('#memory-entries').children;
    assert.equal(structured!.querySelector('h3')!.textContent, '判断接入状态');
    assert.doesNotMatch(structured!.textContent, /结构化字段的重复正文/);
    for (const text of ['已验证','状态标签含义不清','同一页面展示多个状态','只根据文案判断','回归测试通过','viewer/app.js','来源原文'])
      assert.ok(structured!.textContent.includes(text), text);
    assert.deepEqual(structured!.querySelector('ol')!.children.map(node => node.textContent), ['找到数据来源','检查后端判断']);
    assert.deepEqual(legacyFields!.querySelector('ol')!.children.map(node => node.textContent), ['打开 Viewer','检查接入状态']);
    const metadata = structured!.querySelectorAll('details').find(section => section.querySelector('summary')?.textContent === '记录信息');
    assert.ok(metadata);
    assert.equal(metadata.open, false);
    assert.match(metadata.textContent, /xp-1/);
    assert.match(plain!.textContent, /旧记录只有一段正文/);
    const validation = structured!.querySelector('.experience-validation-text')!;
    const expand = structured!.querySelector('.experience-validation-toggle')!;
    assert.equal(expand.hidden, true);
    assert.equal(expand.getAttribute('aria-expanded'), 'false');
    assert.equal(validation.getAttribute('data-expanded'), 'false');
    validation.clientHeight = 60;
    validation.scrollHeight = 100;
    h.windowListeners.resize!();
    assert.equal(expand.hidden, false);
    await expand.click();
    assert.equal(validation.getAttribute('data-expanded'), 'true');
    assert.equal(expand.textContent, '收起');
    await expand.click();
    assert.equal(validation.getAttribute('data-expanded'), 'false');
    assert.equal(expand.textContent, '展开全文');
  });
}

// viewer-navigation
{
  class Element {
    children: Element[] = []; textContent = ''; className = ''; title = ''; value = ''; max = ''; hidden = false; disabled = false; open = false;
    attributes: Record<string, string> = {}; listeners: Record<string, (...args: any[]) => any> = {}; dataset: Record<string, string> = {};
    elements: Record<string, Element> = {};
    classList = { toggle() {} };
    tagName: string;
    constructor(tagName: string) { this.tagName = tagName; }
    append(...nodes: Element[]) { const wasEmpty = !this.children.length; this.children.push(...nodes); if (this.tagName === 'select' && wasEmpty) this.value = nodes[0]?.value ?? ''; }
    replaceChildren(...nodes: Element[]) { this.children = []; this.textContent = ''; if (this.tagName === 'select') this.value = ''; this.append(...nodes); }
    addEventListener(type: string, callback: (...args: any[]) => any) { this.listeners[type] = callback; }
    setAttribute(name: string, value: string) { this.attributes[name] = value; }
    contains(node: Element): boolean { return this === node || this.children.some(child => child.contains(node)); }
    querySelectorAll(selector: string): Element[] {
      return this.children.flatMap(child => [...(selector.startsWith('.') ? child.className.split(' ').includes(selector.slice(1)) : child.tagName === selector) ? [child] : [], ...child.querySelectorAll(selector)]);
    }
    querySelector(selector: string) { return this.querySelectorAll(selector)[0] ?? null; }
    click() { if (!this.disabled) return this.listeners.click?.({ currentTarget: this, target: this }); }
    get text(): string { return this.textContent + this.children.map(node => node.text).join(''); }
  }
  const agentSelector = '#session-filters select[name="agent"]';
  async function harness() {
    const nodes = new Map<string, Element>();
    const node = (selector: string) => {
      if (!nodes.has(selector)) nodes.set(selector, new Element(selector === agentSelector || selector === '#trace-time' ? 'select' : 'div'));
      return nodes.get(selector)!;
    };
    node('#session-filters').elements = { from: new Element('input'), to: new Element('input') };
    const document = { createElement: (tag: string) => new Element(tag), createElementNS: (_ns: string, tag: string) => new Element(tag), querySelector: node, querySelectorAll: () => [], addEventListener() {}, body: new Element('body') };
    (globalThis as any).document = document;
    // @ts-expect-error browser module intentionally has no separate declaration file
    const view = await import('../viewer/view.js');
    const requests: Array<{ path: string; options?: any; finish(body: unknown, status?: number): void }> = [];
    const fetch = (path: string, options: any) => new Promise(resolve => requests.push({ path, options, finish: (body, status = 200) => resolve({ ok: status < 400, status, json: async () => body }) }));
    const source = (await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8')).replace(/^import .*?;\n/gm, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
    const context: any = { ...view, document, fetch, Date, window: { location: { hash: '' }, scrollTo() {}, addEventListener() {} } };
    runInNewContext(source + `\nglobalThis.testApp = {
    setState(next) { state = next; }, setPage(next) { window.location.hash = '#' + next; }, pageName, openSession, renderSessions, renderAgents,
    agentReload() { reload = renderAgents; },
    selection() { return {project: selectedProject,session: selectedSession,page: tracePage}; }
  };`, context);
    const state = {
      bindings: [
        { id: 'codex-one', agentType: 'codex-cli', spaceIds: ['A'] },
        { id: 'claude-one', agentType: 'claude-code', spaceIds: ['B'] },
        { id: 'codex-two', agentType: 'codex-cli', spaceIds: ['C'] },
      ],
      projects: [{id:'p1',name:'同名项目',root:'/one'}, {id:'p2',name:'同名项目',root:'/two'}], tasks: [], batches: [], recalls: [], diagnostics: [],
      sessions: [
        {id:'new',objectId:'codex-one',projectId:'p1',agentType:'codex-cli',title:'较晚任务',sourceStartedAt:'2026-11-18T12:00:00Z',cwd:'/one',turnCount:1},
        {id:'old',objectId:'claude-one',projectId:'p1',agentType:'claude-code',title:'较早任务',sourceStartedAt:'2026-11-18T09:00:00Z',cwd:'/one',turnCount:1},
        {id:'other',objectId:'codex-two',projectId:'p2',agentType:'codex-cli',title:'另一个项目任务',sourceStartedAt:'2026-11-18T10:00:00Z',cwd:'/two',turnCount:1},
      ],
    };
    const initialPage = context.testApp.pageName();
    context.testApp.setState(state); context.testApp.setPage('sessions'); context.testApp.renderSessions(false);
    const changeAgent = (value: string) => { node(agentSelector).value=value; node(agentSelector).listeners.change(); };
    const chooseProject = (root: string) => { const button=node('#trace-project-options').children.find(option=>option.text.includes(root)); assert.ok(button, `project option ${root}`); button.click(); };
    return { app: context.testApp, initialPage, node, requests, state, changeAgent, chooseProject };
  }

  test('Viewer opens Projects & Spaces first and keeps the Overview route accessible', async () => {
    const html = await readFile(new URL('../viewer/index.html', import.meta.url), 'utf8');
    assert.deepEqual(Array.from(html.matchAll(/class="nav(?: active)?" data-page="([a-z]+)"/g), match => match[1]),
      ['projects', 'memories', 'sessions', 'agents', 'overview']);
    assert.match(html, /class="nav active" data-page="projects"/);
    const { app, initialPage } = await harness();
    assert.equal(initialPage, 'projects');
    app.setPage('missing');
    assert.equal(app.pageName(), 'projects');
    app.setPage('overview');
    assert.equal(app.pageName(), 'overview');
  });

  test('session groups use update dates and late pages cannot overwrite a newer selection', async () => {
    const h = await harness();
    const [first, second] = h.state.sessions;
    Object.assign(second!, { updatedAt: '2026-11-20T12:00:00Z' });
    h.app.renderSessions(false);
    const list = h.node('#session-list');
    assert.equal(list.querySelectorAll('.trace-day').length, 2);
    assert.match(list.text, /较早任务.*较晚任务/);
    const pending = h.app.openSession(first!.id);
    const latest = h.app.openSession(second!.id, 2);
    const page = (session: typeof first) => ({ session, page: 2, size: 10, total: 12,
      groups: ['one', 'two'].map(content => ({ traces: [{ message: { role: 'user', content } }] })) });
    h.requests[1]!.finish(page(second));
    await latest;
    h.requests[0]!.finish(page(first));
    await pending;
    const detail = h.node('#session-detail');
    assert.match(detail.text, /较早任务.*第 11 轮.*第 12 轮/);
    assert.deepEqual(detail.querySelectorAll('.trace-toggle').map(button => button.attributes['aria-expanded']), ['true', 'false']);
    assert.equal(detail.querySelectorAll('.trace-user').length, 1);
  });

  test('a session expiring between list and detail disappears without an empty reading pane', async () => {
    const h = await harness();
    const expired = h.state.sessions[0]!;
    const pending = h.app.openSession(expired.id);
    h.requests[0]!.finish({session:expired,total:0,groups:[],tracesExpired:true});
    await pending;
    assert.doesNotMatch(h.node('#session-list').text,/较晚任务/);
    assert.equal(h.node('#trace-session-count').text,'2 个会话');
    assert.doesNotMatch(h.node('#session-detail').text,/较晚任务|暂无可展示轮次/);
    assert.notEqual(h.app.selection().session,expired.id);
    assert.equal(h.requests.length,2);
    const next = h.state.sessions.find(s => s.id === h.app.selection().session);
    h.requests[1]!.finish({session:next,total:1,groups:[{traces:[{message:{role:'user',content:'remaining'}}]}]});
    await new Promise(resolve => setImmediate(resolve));
    assert.match(h.node('#session-detail').text,/remaining/);
  });

  test('a slow session refresh keeps the current reading and retries only the failed detail', async () => {
    const h = await harness();
    const session = h.state.sessions[0]!;
    const detail = h.node('#session-detail');
    const result = { session, total: 1, groups: [{ traces: [{ message: { role: 'user', content: 'existing content' } }] }] };
    const initial = h.app.openSession(session.id);
    assert.doesNotMatch(detail.text, /正在读取/);
    assert.equal(detail.attributes['aria-busy'], 'true');
    h.requests[0]!.finish(result);
    await initial;
    const refresh = h.app.openSession(session.id);
    assert.match(detail.text, /existing content/);
    h.requests[1]!.finish({error:'unavailable'}, 400);
    await refresh;
    assert.match(detail.text, /existing content/);
    assert.equal(detail.attributes['aria-busy'], 'false');
    const retry = detail.querySelectorAll('button').find(node => node.text === '重试');
    assert.ok(retry);
    const retried = retry.click();
    assert.equal(h.requests[2]!.path, h.requests[1]!.path);
    h.requests[2]!.finish(result);
    await retried;
    assert.doesNotMatch(detail.text, /重试/);
  });

  test('session info starts open and folds independently of the turn filter and title', async () => {
    const h = await harness();
    const session = h.state.sessions[0]!;
    const loading = h.app.openSession(session.id);
    h.requests[0]!.finish({ session, total: 2, groups: ['complete', 'incomplete'].map(captureStatus => ({
      captureStatus, executionStatus: 'completed', uploadStatus: captureStatus === 'complete' ? 'local_only' : 'blocked',
      missingTime: true, startedAt: captureStatus === 'complete' ? null : 'invalid',
      traces: [{ message: { role: 'user', content: captureStatus } }],
    })) });
    await loading;
    const header = h.node('#session-detail').querySelector('.trace-reading-heading')!;
    const tools = header.querySelector('.trace-session-tools')!;
    const toggle = tools.querySelector('button')!, filter = tools.querySelector('select')!;
    const metadata = header.querySelector('.metadata')!;
    assert.equal(header.querySelector('h2')!.text, session.title);
    assert.ok(!tools.contains(header.querySelector('h2')!));
    assert.equal(toggle.attributes['aria-expanded'], 'true');
    assert.equal(metadata.hidden, false);
    assert.match(metadata.text, /同名项目/);
    await toggle.click();
    assert.equal(toggle.attributes['aria-expanded'], 'false');
    assert.equal(metadata.hidden, true);
    assert.ok(!metadata.contains(filter));
    const turns = h.node('#session-detail').querySelectorAll('.trace-turn');
    assert.equal(filter.value, 'all');
    assert.deepEqual(turns.map(turn => turn.hidden), [false, false]);
    assert.equal(turns[1]!.querySelector('.trace-toggle')!.attributes['aria-expanded'], 'false');
    for (const turn of turns) {
      const heading = turn.querySelector('.trace-toggle')!;
      assert.equal(heading.querySelectorAll('.turn-status').length, 0);
      assert.doesNotMatch(heading.text, /执行结束|采集完整|采集有缺口|仅本地保留|上传受阻|缺少原始时间|原始时间缺失/);
    }
    filter.value = 'normal'; filter.listeners.change!();
    assert.deepEqual(turns.map(turn => turn.hidden), [false, true]);
    await toggle.click();
    assert.equal(metadata.hidden, false);
    assert.equal(filter.value, 'normal');
  });

  test('turn filters are page-local and preserve original numbers and incomplete traces', async () => {
    const h = await harness(), session = h.state.sessions[0]!, detail = h.node('#session-detail');
    const page = (page: number) => ({ session, total: 18, page, size: 10,
      groups: Array.from({ length: page === 1 ? 10 : 8 }, (_, i) => ({
        captureStatus: (i + 1) % 5 ? 'incomplete' : 'complete',
        traces: [{ message: { role: 'user', content: 'original question' } }],
      })) });
    const loading = h.app.openSession(session.id);
    h.requests[0]!.finish(page(1));
    await loading;
    const visible = () => detail.querySelectorAll('.trace-turn').filter(turn => !turn.hidden)
      .map(turn => turn.querySelector('strong')!.text);
    assert.equal(visible().length, 10);
    const filter = detail.querySelector('select')!;
    filter.value = 'normal'; filter.listeners.change!();
    assert.deepEqual(visible(), ['第 5 轮', '第 10 轮']);
    const next = detail.querySelector('.pagination')!.querySelectorAll('button')[1]!.click();
    h.requests[1]!.finish(page(2));
    await next;
    assert.equal(detail.querySelector('select')!.value, 'all');
    assert.deepEqual(visible(), Array.from({ length: 8 }, (_, i) => `第 ${i + 11} 轮`));
    assert.match(detail.querySelector('.trace-user')!.text, /original question/);
  });

  test('Agent then project selection isolates equal names, scopes options and restores each Agent project', async () => {
    const h=await harness();
    assert.equal(h.app.selection().project,undefined);
    assert.match(h.node('#session-list').text,/较晚任务.*另一个项目任务.*较早任务/);
    h.changeAgent('codex-cli');
    assert.match(h.node('#trace-project-options').text,/\/one.*\/two/);
    assert.ok(!h.node('#session-list').text.includes('较早任务'));
    h.chooseProject('/two');
    assert.equal(h.app.selection().project,'p2');
    assert.match(h.node('#session-list').text,/另一个项目任务/);
    assert.ok(!h.node('#session-list').text.includes('较晚任务'));
    h.changeAgent('claude-code');
    assert.ok(!h.node('#trace-project-options').text.includes('/two'));
    h.chooseProject('/one');
    h.changeAgent('codex-cli');
    assert.equal(h.app.selection().project,'p2');
    assert.equal(h.app.selection().session,'other');
    assert.equal(h.app.selection().page,1);
  });

  test('Kimi Code shows the minimum and tells users to upgrade unsupported installations', async () => {
    const h = await harness();
    h.app.setPage('agents');
    const loading = h.app.renderAgents();
    h.requests.at(-1)!.finish([{id:'kimi-code',name:'Kimi Code',detected:true,version:'2.6.2',
      minimumVersion:'2.8.1',versions:['2.8.1'],support:'incompatible',installed:true}]);
    await loading;
    const card = h.node('#agent-list').children[0]!;
    assert.match(card.text,/2\.8\.1 及以上.*不兼容.*升级到 2\.8\.1/);
    const [repair,uninstall] = card.querySelectorAll('button');
    assert.equal(repair!.disabled,true);
    assert.equal(uninstall!.disabled,false);
  });

  test('WorkBuddy shows its inclusive minimum and keeps uninstall available on unsupported hosts', async () => {
    const h = await harness();
    h.app.setPage('agents');
    const render = async (version: string | null, support: string, installed = false) => {
      const loading = h.app.renderAgents();
      h.requests.at(-1)!.finish([{ id: 'workbuddy', name: 'WorkBuddy desktop', detected: !!version, version,
        minimumVersion: '5.13.1', versions: ['5.13.1'], support, installed }]);
      await loading;
      const card = h.node('#agent-list').children[0]!;
      assert.match(card.text, /5\.13\.1 及以上/);
      return card;
    };
    const supported = await render('5.13.1', 'range-matched');
    assert.equal(supported.querySelector('button')!.disabled, false);
    const absent = await render(null, 'not-detected');
    assert.equal(absent.querySelector('button'), null);
    const old = await render('5.13.0', 'incompatible', true);
    assert.match(old.text, /不兼容.*升级到 5\.13\.1/);
    const [repair, uninstall] = old.querySelectorAll('button');
    assert.equal(repair!.disabled, true);
    assert.equal(uninstall!.disabled, false);
  });

  test('Agent cards hide setup when the host is missing and keep existing integration controls', async () => {
    const h = await harness();
    h.app.setPage('agents');
    const loading = h.app.renderAgents();
    h.requests.at(-1)!.finish([
      { id: 'pi', name: 'Pi', installed: false, detected: false, support: 'not-detected' },
      { id: 'qwenwork-cn', name: '千问办公', installed: false, detected: false, support: 'not-detected' },
      { id: 'grok-build', name: 'Grok Build', installed: true, detected: false, support: 'not-detected' },
    ]);
    await loading;
    const [pi, qwen, grok] = h.node('#agent-list').children;
    assert.equal(pi!.querySelector('button'), null);
    assert.equal(qwen!.querySelector('button'), null);
    assert.equal(qwen!.querySelector('input'), null);
    assert.match(grok!.text, /未检测到宿主/);
    assert.ok(grok!.querySelectorAll('button').some(button => button.text === '停止接入' && !button.disabled));
  });

  test('usage notes switch language in place and preserve the entered QwenWork Skill directory', async () => {
    const { profiles } = await import('../src/adapters/registry.ts');
    // @ts-expect-error Viewer translations are plain browser JavaScript.
    const { getLanguage, setLanguage } = await import('../viewer/i18n.js');
    const h = await harness();
    const list = h.node('#agent-list'), previous = getLanguage();
    const agents = profiles.filter(profile => profile.limitations?.length);
    try {
      setLanguage('zh', list);
      h.app.setPage('agents');
      const loading = h.app.renderAgents();
      h.requests.at(-1)!.finish(agents.map(agent => ({ ...agent, detected: true, installed: false })));
      await loading;
      const notes = list.querySelectorAll('.agent-notes');
      assert.equal(notes.length, agents.length);
      for (const group of notes) for (const item of group.children) assert.match(item.text, /\p{Script=Han}/u);
      const directory = list.querySelector('input')!;
      directory.value = '/examples/qwenwork/skills';
      setLanguage('en', list);
      for (const group of notes) for (const item of group.children) assert.doesNotMatch(item.text, /\p{Script=Han}/u);
      assert.match(list.text, /Usage Notes/);
      assert.equal(list.querySelector('input'), directory);
      assert.equal(directory.value, '/examples/qwenwork/skills');
      assert.equal(directory.attributes.placeholder, 'Enter an absolute path');
      setLanguage('zh', list);
      assert.equal(directory.attributes.placeholder, '输入绝对路径');
    } finally { setLanguage(previous, list); }
  });

  test('Grok distinguishes failed route checks from a successful installation', async () => {
    for (const route of ['conflict', 'unverified']) {
      const h = await harness();
      h.app.setPage('agents'); h.app.agentReload();
      const agent = { id:'grok-build', name:'Grok Build', detected:true, installed:true, versions:['2.0.21'], support:'version-matched' };
      const loading = h.app.renderAgents();
      h.requests.at(-1)!.finish([agent]);
      await loading;
      const pending = h.node('#agent-list').querySelector('button')!.click();
      h.requests.at(-1)!.finish({installed:true,mcp:{status:'configured',route}});
      await new Promise(resolve => setImmediate(resolve));
      h.requests.at(-1)!.finish([agent]);
      await pending;
      assert.match(h.node('#agent-notice').text,/grok mcp list --json.*--agent grok-build/);
      assert.doesNotMatch(h.node('#agent-notice').text,/已更新 MemOS/);
    }
  });

  test('Cursor shows the exclusive build range and disables only incompatible installation and repair', async () => {
    const h = await harness();
    h.app.setPage('agents');
    const cursor = { id: 'cursor-cli', name: 'Cursor CLI', detected: true, versions: [], versionBefore: '2026.12.04' };
    const render = async (version: string, support: string, installed: boolean) => {
      const loading = h.app.renderAgents();
      h.requests.at(-1)!.finish([{ ...cursor, version, support, installed },
        { id: 'grok-build', name: 'Grok Build', detected: true, installed: false, versions: ['2.0.21'], support: 'version-matched' }]);
      await loading;
      const [card, grok] = h.node('#agent-list').children;
      assert.match(card!.text, /早于 2026\.12\.04/);
      assert.equal(grok!.querySelector('button')!.disabled, false);
      return card!;
    };
    const legacy = await render('2026.11.22-e9042b2', 'range-matched', false);
    assert.match(legacy.text, /符合范围/);
    assert.equal(legacy.querySelector('button')!.disabled, false);
    const newer = await render('2026.12.04-3564be9', 'incompatible', false);
    assert.match(newer.text, /不兼容.*Grok Build/);
    const install = newer.querySelector('button')!;
    assert.equal(install.text, '接入 MemOS');
    assert.equal(install.disabled, true);
    const before = h.requests.length;
    install.click();
    assert.equal(h.requests.length, before);
    const stale = await render('grok 2.0.21 [unified]', 'incompatible', true);
    const [update, uninstall] = stale.querySelectorAll('button');
    assert.equal(update!.disabled, true);
    assert.equal(uninstall!.text, '停止接入');
    assert.equal(uninstall!.disabled, false);
  });

  test('Agent cards are usable before Codex authorization and ignore stale responses', async () => {
    const h = await harness();
    h.app.setPage('agents');
    const list = h.node('#agent-list');
    const render = async (backgroundAuthorization = false) => {
      const done = h.app.renderAgents({ backgroundAuthorization });
      h.requests.at(-1)!.finish([{ id: 'codex-cli', installed: true }, { id: 'qwenwork-cn', installed: false, detected: true }]);
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(h.requests.at(-1)!.path, '/api/adapters/codex-cli/authorization');
      assert.equal(list.children.length, 2);
      assert.match(list.text, /正在检查授权/);
      assert.doesNotMatch(list.text, /已获信任并启用|待授权/);
      return { done, auth: h.requests.at(-1)! };
    };
    const first = await render(true);
    await first.done; // Page refresh finishes while the authorization request is still pending.
    const latest = await render();
    const input = list.querySelector('input')!;
    input.value = 'custom-directory';
    latest.auth.finish({status: 'pending'});
    await latest.done;
    first.auth.finish({status: 'active'});
    await new Promise(resolve => setImmediate(resolve));
    assert.match(list.text, /待授权/);
    assert.doesNotMatch(list.text, /已获信任并启用/);
    assert.equal(list.querySelector('input'), input);
    assert.equal(input.value, 'custom-directory');
    const away = await render();
    h.app.setPage('sessions');
    away.auth.finish({status: 'active'});
    await away.done;
    assert.doesNotMatch(list.text, /已获信任并启用/);
  });

  test('Agent installation shows pending and failure at its own card, then changes state after a successful retry', async () => {
    const h = await harness();
    h.app.setPage('agents'); h.app.agentReload();
    const agent = { id: 'qwenwork-cn', name: '千问办公', installed: false, detected: true, versions: ['2.3.4'] };
    const loading = h.app.renderAgents(); h.requests.at(-1)!.finish([agent]); await loading;
    const card = h.node('#agent-list').children[0]!;
    assert.match(card.text, /未接入/);
    const directory = card.querySelector('input');
    assert.ok(directory, 'first installation must accept the host-provided directory before it exists');
    assert.doesNotMatch(card.text, /需手动指定/);
    directory.value = '  ';
    const install = card.querySelector('button')!;
    const pending = install.click();
    assert.equal(install.disabled, true);
    const notice = card.querySelector('.notice');
    assert.ok(notice, 'installation feedback must be visible inside the clicked Agent card');
    assert.equal(notice.hidden, false);
    assert.match(notice.text, /正在安装/);
    assert.equal(h.requests.at(-1)!.path, '/api/adapters/qwenwork-cn/install');
    assert.deepEqual(JSON.parse(h.requests.at(-1)!.options.body), {});
    h.requests.at(-1)!.finish({ error: 'Cannot identify the current QwenWork account. Specify its personal Skill directory in Viewer.' }, 400);
    await pending;
    assert.equal(install.disabled, false);
    assert.match(notice.text, /失败.*指定/);
    assert.match(notice.className, /error/);
    assert.equal(directory.value, '  ');
    directory.value = '/fixtures/agent-home/.qwenworkcn/identities/' + 'b'.repeat(64) + '/skills';
    const retry = install.click();
    assert.match(notice.text, /正在安装/);
    assert.equal(JSON.parse(h.requests.at(-1)!.options.body).skillDirectory, directory.value);
    h.requests.at(-1)!.finish({ installed: true });
    await new Promise(resolve => setImmediate(resolve));
    h.requests.at(-1)!.finish([{ ...agent, installed: true }]);
    await retry;
    assert.equal(h.node('#agent-notice').text, '已完成 MemOS 接入配置，重启 千问办公 后生效');
    assert.match(h.node('#agent-list').text, /已接入/);
    assert.doesNotMatch(h.node('#agent-list').text, /接入 MemOS/);
  });
}
