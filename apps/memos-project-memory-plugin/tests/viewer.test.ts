import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';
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

  test('binding relationships render only Agent, project and Space columns', () => {
    const previous = (globalThis as any).document;
    (globalThis as any).document = { createElement: (tag: string) => new Node(tag) };
    try {
      let opened: unknown;
      const scope = { id: 'scope', agentType: 'codex-cli', name: '当前项目', root: '/project', spaceIds: ['space'],
        history: { status: 'ready', pending: 101, canUpload: true, automatic: [{ spaceId: 'space', phase: 'upload' }] } };
      const table = view.projectBindingTable([scope], [{ agentId: 'codex-cli', name: 'ChatGPT' }], (project: unknown) => { opened = project; }) as Node;
      const rows = all(table).filter(node => node.tagName === 'tr');
      assert.deepEqual(rows[0]!.children.map(node => node.text), ['Agent', '项目名称', '已绑定 Space']);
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
    assert.deepEqual(all(card).filter(node => node.tagName === 'time').slice(1).map(node => node.text), [
      view.dateText(new Date(chat), true).toString(), view.t('原始时间缺失').toString(), view.t('原始时间缺失').toString(),
    ]);
  });
}

// viewer-memories
{
  class Element {
    children: Element[] = []; value = ''; className = ''; hidden = false; disabled = false; open = false; focused = false; isConnected = true;
    attributes: Record<string, string> = {}; dataset: Record<string, string> = {}; elements: Record<string, Element> = {};
    listeners: Record<string, (...args: any[]) => any> = {}; classList = { toggle() {} }; private content = '';
    tagName: string;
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
  ]};
  const defaultSpaces = topicRows.map(({space_id, space_name, project_roots}) => ({space_id, space_name, project_roots}));
  async function harness(handler: (path: string, options: RequestInit) => unknown,
    health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0}, spaces = defaultSpaces) {
    const nodes = new Map<string, Element>(), requests: string[] = [];
    const timers: (() => void)[] = [];
    let verifyScope: (() => Response) | undefined;
    let focus!: () => Promise<void>;
    const node = (selector: string) => {
      if (!nodes.has(selector)) nodes.set(selector, new Element());
      return nodes.get(selector)!;
    };
    const document = {querySelector: node, querySelectorAll: () => [], createElement: (tag: string) => new Element(tag),
      createElementNS: (_ns: string, tag: string) => new Element(tag), addEventListener() {}, body: new Element('body')};
    (globalThis as any).document = document;
    // @ts-expect-error viewer intentionally uses plain browser JavaScript
    const view = await import('../viewer/view.js');
    const source = (await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8'))
      .replace(/^import .*?;\n/gm, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
    // @ts-expect-error Browser pager is plain JavaScript.
    const { TopicPager } = await import('../viewer/topic-pager.js');
    const context: any = {...view, TopicPager, document, Date, URLSearchParams, AbortController, AbortSignal,
      setTimeout(callback: () => void) { return timers.push(callback); }, window:{location:{hash:'#memories'},
        addEventListener(name:string, fn: typeof focus) { if (name === 'focus') focus = fn; }},
      fetch: async (path: string, options: RequestInit) => {
        requests.push(path);
        const match = new Headers(options.headers).get('If-Match');
        if (path.startsWith('/api/memories/topic-scope')) {
          const etag = '"scope-' + health.spaceAccessRevision + '"';
          if (match && verifyScope) return verifyScope();
          if (match) return new Response(null, {status: match === etag ? 204 : 412});
          return Response.json({spaces}, {headers: {ETag:etag}});
        }
        const data = path === '/api/config' && context.window.location.hash !== '#overview' ? {connectionConfigured:true} : path === '/api/health' ? health :
          path === '/api/memories/filters' ? filterOptions : await handler(path, options);
        if (data instanceof Response) return data;
        if (data === topics) {
          const id = new URL(path, 'http://viewer').searchParams.get('space_id');
          return Response.json(page('topic_detail_list', topicRows.filter(row => row.space_id === id)));
        }
        return {ok: true, json: async () => data};
      }};
    runInNewContext(source + '\nglobalThis.check = checkConnection; globalThis.start = reload; globalThis.queryAt = memoryQuery;', context);
    const click = (selector: string, label: string) => {
      const target = node(selector).querySelectorAll('button').find(item => item.textContent.includes(label));
      assert.ok(target, label); return target.click();
    };
    return {timers, focus, verify(fn: () => Response) { verifyScope = fn; },
      check: context.check, start: context.start, queryAt: context.queryAt, node, requests, click, window: context.window};
  }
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
    await h.start();
    assert.equal(h.requests.filter(path => path.includes('/topics?')).length, 1);
    for (let i = 0; i < 6; i++) await h.check();
    assert.equal(h.requests.filter(path => path.includes('/topics?')).length, 1);
    assert.equal(h.timers.length, 0);
    assert.match(h.node('#memory-topic-pages').textContent, /重试/);
  });

  test('a partially loaded page retries the failed Space without dropping earlier rows', async () => {
    let fail = true;
    const h = await harness((path, options) => {
      assert.equal(new Headers(options.headers).get('If-Match'), '"scope-0"');
      if (path.includes('space_id=b') && fail) throw new DOMException('timeout', 'TimeoutError');
      return topics;
    });
    await h.start();
    assert.match(h.node('#memory-topics').textContent, /版本发布/);
    assert.doesNotMatch(h.node('#memory-topics').textContent, /上线通知/);
    assert.match(h.node('#notice').textContent, /Space b .*请求超时/);
    fail = false;
    await h.click('#memory-topic-pages', '重试');
    assert.match(h.node('#memory-topics').textContent, /版本发布.*上线通知/);
    assert.equal(h.requests.filter(p => p.includes('space_id=space%2Fa')).length, 1);
    assert.equal(h.requests.filter(p => p.includes('space_id=b')).length, 2);
    assert.match(h.node('#memory-topic-count').textContent, /共 2 个 Topic/);
  });

  test('an exhausted empty tail stays on the last full page', async () => {
    const spaces = Array.from({length: 12}, (_, id) => ({...oneSpace[0]!, space_id: String(id)}));
    const h = await harness(path => page('topic_detail_list', path.includes('space_id=0&') ?
      Array.from({length:10}, (_, i) => ({id:String(i), topic_name:'record-' + i})) : []), undefined, spaces);
    await h.start();
    await new Promise(resolve => setImmediate(resolve));
    const reads = () => h.requests.filter(p => p.includes('/topics?'));
    assert.ok(reads().length <= 6);
    assert.match(h.node('#memory-topic-count').textContent, /已加载 10/);
    await h.click('#memory-topic-pages', '继续查找');
    assert.equal(reads().length, 12);
    assert.match(h.node('#memory-topics').textContent, /record-9/);
    assert.match(h.node('#memory-topic-count').textContent, /共 10 个 Topic/);
    assert.equal(h.node('#memory-topic-pages').textContent, '');
  });

  test('prefetched pages require a current scope even when returning from cache', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0};
    const h = await harness(path => {
      const n = Number(new URL(path,'http://viewer').searchParams.get('page'));
      return page('topic_detail_list',Array.from({length:10},(_,i)=>({id:n+'-'+i,topic_name:'cached-'+n})),n,20);
    }, health, oneSpace);
    await h.start();
    await h.click('#memory-topic-pages','下一页');
    assert.match(h.node('#memory-topics').textContent, /cached-2/);
    health.spaceAccessRevision++;
    await h.click('#memory-topic-pages','上一页');
    assert.doesNotMatch(h.node('#memory-topics').textContent, /cached/);
    assert.match(h.node('#notice').textContent, /权限或绑定/);
    assert.equal(h.requests.filter(p => p.includes('/topics?')).length, 2);
    assert.equal(h.node('#memory-topics').getAttribute('aria-busy'), 'false');
  });

  test('late account sync cannot clear a newer Agent selection, even when access changed', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0};
    let finish!: (data: unknown) => void, pending!: AbortSignal;
    const h = await harness((path, options) => {
      if (path !== '/api/memories/spaces') return topics;
      pending = options.signal!;
      return new Promise(resolve => { finish = resolve; });
    }, health);
    await h.start();
    const refresh = h.node('#refresh').click();
    const agent = h.node('#memory-agent');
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
    await h.start();
    for (const [name,value] of [['agent','codex'],['project','p1']] as const) {
      const field = h.node('#memory-' + name);
      field.value = value;
      await field.listeners.change!();
    }
    const before = h.requests.length;
    await h.node('#refresh').click();
    assert.deepEqual(h.requests.slice(before).filter(p => p.includes('topic-scope')),
      ['/api/memories/topic-scope?agent=codex&project=p1']);
    assert.equal(h.node('#memory-project').value, 'p1');
    assert.equal(h.node('#memory-agent').value, 'codex');
  });

  test('a failed scope check discards the current page and blocks the cached destination', async () => {
    const h = await harness(path => {
      const n = Number(new URL(path,'http://viewer').searchParams.get('page'));
      return page('topic_detail_list', Array.from({length:10},(_,i)=>({id:n+'-'+i,topic_name:'cached-'+n})),n,20);
    }, undefined, oneSpace);
    await h.start();
    await h.click('#memory-topic-pages','下一页');
    assert.match(h.node('#memory-topics').textContent, /cached-2/);
    h.verify(() => new Response(null, {status:500}));
    await h.click('#memory-topic-pages','上一页');
    assert.doesNotMatch(h.node('#memory-topics').textContent, /cached/);
    assert.equal(h.node('#memory-topic-count').textContent, '');
    assert.equal(h.node('#memory-topic-pages').textContent, '');
    assert.equal(h.node('#memory-topics').getAttribute('aria-busy'), 'false');
    assert.match(h.node('#notice').textContent, /校验/);
    assert.equal(h.requests.filter(p => p.includes('/topics?')).length, 2);
  });

  for (const failure of ['timeout', 'unexpected 200']) {
    test('focus verification clears an open drawer and list on ' + failure, async () => {
      const h = await harness(path => path.includes('/topics?') ? topics : entry('private detail'));
      await h.start();
      await h.click('#memory-topics', '版本发布');
      h.verify(() => {
        if (failure === 'timeout') throw new DOMException('Timed out','TimeoutError');
        return Response.json({spaces:defaultSpaces});
      });
      await h.focus();
      assert.equal(h.node('#memory-dialog').open, false);
      assert.equal(h.node('#memory-entries').textContent, '');
      assert.doesNotMatch(h.node('#memory-topics').textContent, /版本发布/);
      assert.equal(h.timers.length, 0);
    });
  }

  test('refresh drops the old list, coalesces double clicks and stops if verification fails', async () => {
    const h = await harness(path => {
      if (path.endsWith('/spaces')) throw new DOMException('timeout', 'TimeoutError');
      return topics;
    });
    await h.start();
    await Promise.all([h.node('#refresh').click(), h.node('#refresh').click()]);
    assert.equal(h.requests.filter(p => p.endsWith('/spaces')).length, 1);
    assert.doesNotMatch(h.node('#memory-topics').textContent, /版本发布/);
    assert.match(h.node('#memory-topics').textContent, /读取失败/);
    assert.equal(h.node('#memory-topics').getAttribute('aria-busy'), 'false');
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
    await h.start();
    assert.equal(h.timers.length, 1);
    fail = false;
    health.state = 'ready';
    await Promise.all([h.check(), h.timers[0]!()]);
    assert.equal(h.requests.filter(p => p.includes('space_id=space%2Fa')).length, 1);
    assert.equal(h.requests.filter(p => p.includes('space_id=b')).length, 2);
    assert.match(h.node('#memory-topics').textContent, /版本发布.*上线通知/);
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
    await h.start();
    assert.ok(cancelled);
    assert.match(h.node('#notice').textContent, /权限或绑定/);
    assert.equal(h.node('#memory-topics').getAttribute('aria-busy'), 'false');
    assert.equal(h.timers.length, 0);
  });

  test('Viewer accepts the current backend API version and loads page data', async () => {
    const h = await harness(() => topics);
    await h.start();
    assert.ok(h.requests.some(path => path.startsWith('/api/memories/topics?')));
  });
  test('space cells span all rows in their page group, list uses only topic_summary, and the drawer shows topic dates and ID', async () => {
    const records = [{id:'a1',space_id:'a',space_name:'共享名称',project_roots:['/p'],topic_name:'第一项',topic_summary:'真正摘要',topic_description:'详细描述',create_time:'2026-12-09T12:00:00Z'},
      {id:'b1',space_id:'b',space_name:'共享名称',topic_name:'第二个空间',topic_summary:'其他摘要'},
      {id:'a2',space_id:'a',space_name:'共享名称',topic_name:'第二项',topic_description:'不得用作摘要'}];
    const h = await harness(path => path.includes('/topics?') ? page('topic_detail_list',
      records.filter(row => row.space_id === new URL(path,'http://viewer').searchParams.get('space_id'))) : entry('e'),
      undefined, records.slice(0,2).map(({space_id,space_name,project_roots = []}) => ({space_id,space_name,project_roots})));
    await h.start();
    const rows = h.node('#memory-topics').children;
    assert.deepEqual(rows.map(row => row.children.length), [3,2,3]);
    assert.equal(rows[0]!.children[0]!.getAttribute('rowspan'), '2');
    assert.equal(rows[0]!.children[2]!.textContent,'真正摘要');
    assert.equal(rows[1]!.children[1]!.textContent,'—');
    await h.click('#memory-topics','第一项');
    assert.equal(h.node('#memory-topic-id').textContent,'a1');
    assert.match(h.node('#memory-created').textContent,/2026/);
    assert.equal(h.node('#memory-updated').textContent,'—');
  });

  test('agent narrows projects and resets the list, Shanghai date filters reach cloud pagination and survive refresh', async () => {
    const h = await harness(path => {
      const n = Number(new URL(path,'http://viewer').searchParams.get('page'));
      return page('topic_detail_list',Array.from({length:n === 3 ? 5 : 10},(_,i)=>({id:n+'-'+i,topic_name:path})),n,25);
    }, undefined, oneSpace);
    const change = (id: string, value: string) => { const field=h.node(id); field.value=value; return field.listeners.change!({target:field}); };
    const params = () => new URL(h.requests.filter(path=>path.includes('topics?') && path.includes('page=1')).at(-1)!, 'http://viewer').searchParams;
    await h.start(); await h.click('#memory-topic-pages','下一页');
    assert.match(h.node('#memory-agent').textContent,/ChatGPT/);
    await change('#memory-agent','codex');
    assert.equal(params().get('page'),'1'); assert.equal(params().get('agent'),'codex');
    assert.deepEqual(h.node('#memory-project').children.map(node=>node.value),['','p1']);
    await change('#memory-project','p1'); assert.equal(params().get('project'),'p1');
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
    await change('#memory-agent','claude'); assert.equal(params().has('project'),false);
  });
  test('a slow page for the previous agent cannot replace the current filter results', async () => {
    let finish!: (body: unknown) => void;
    const h = await harness(path => path.includes('agent=codex') ? new Promise(resolve => {finish = resolve;}) :
      page('topic_detail_list',[{id:'current',space_id:'s',topic_name:path}]), undefined, oneSpace);
    await h.start();
    const agent=h.node('#memory-agent');
    agent.value='codex'; const slow=agent.listeners.change!({target:agent});
    await new Promise(resolve => setImmediate(resolve));
    agent.value='claude'; await agent.listeners.change!({target:agent});
    finish(page('topic_detail_list',[{id:'stale',space_id:'s',topic_name:'旧筛选已过期'}])); await slow;
    assert.match(h.node('#memory-topics').textContent,/agent=claude/);
    assert.doesNotMatch(h.node('#memory-topics').textContent,/旧筛选已过期/);
  });
  test('tabs retain independent pages, late responses cannot overwrite the active tab, and a failed refresh preserves records', async () => {
    let fail = false, slow = false, finish: (body: unknown) => void = () => {};
    const h = await harness(path => {
      if (fail) throw new Error('云端暂不可用');
      if (path.includes('/topics?')) return topics;
      if (slow && path.includes('type=experience')) return new Promise(resolve => {finish = resolve;});
      return page('entry_detail_list', [{id: 'e', content: path}], path.includes('page=2') ? 2 : 1, 14);
    });
    await h.start(); await h.click('#memory-topics', '版本发布');
    await h.click('#memory-entry-pages', '下一页');
    assert.match(h.node('#memory-entries').textContent, /page=2/);
    slow = true;
    const pending = h.click('#memory-types', '经验');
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
      if (path === '/api/memories/spaces') { health.spaceAccessRevision++; return { list: [] }; }
      if (path.startsWith('/api/memories/access?')) {
        const query = new URL(path,'http://localhost').searchParams;
        assert.equal(query.get('space_id'),'space/a');
        assert.equal(query.get('since'),'0');
        return {current:true};
      }
      return path.includes('/topics?') ? topics : entry('current-' + health.spaceAccessRevision);
    },health);
    await h.start(); await h.click('#memory-topics','版本发布');
    await h.node('#refresh-memory-entries').click();
    assert.equal(h.node('#memory-dialog').open,true);
    assert.match(h.node('#memory-entries').textContent,/current-1/);
  });

  test('manual access refresh closes a revoked Topic and discards a late detail response', async () => {
    const health = {apiVersion:LOCAL_API_VERSION, spaceAccessRevision:0};
    let finish!: (body: unknown) => void;
    const h = await harness(path => {
      if (path === '/api/memories/spaces') { health.spaceAccessRevision++; return { list: [] }; }
      if (path.startsWith('/api/memories/access?')) return { current:false };
      if (path.includes('/topics?')) return health.spaceAccessRevision ? page('topic_detail_list',[]) : topics;
      return new Promise(resolve => { finish = resolve; });
    },health);
    await h.start();
    const pending = h.click('#memory-topics','版本发布');
    await h.node('#refresh-memory-entries').click();
    finish(entry('已撤权的内容')); await pending;
    assert.equal(h.node('#memory-dialog').open, false);
    assert.doesNotMatch(h.node('#memory-topics').textContent,/版本发布/);
    assert.equal(h.node('#memory-summary').textContent,'');
    assert.doesNotMatch(h.node('#memory-entries').textContent,/已撤权的内容/);
    assert.equal(h.requests.filter(path => path === '/api/memories/spaces').length,1);
  });

  test('closing the topic cancels pending results arriving for that dialog instance', async () => {
    let finish: (body: unknown) => void = () => {};
    const h = await harness(path => path.includes('/topics?') ? topics :
      path.includes('topic_id=topic_1') ? new Promise(resolve => {finish = resolve;}) : entry('新话题内容'));
    await h.start();
    const pending = h.click('#memory-topics', '版本发布');
    h.node('#close-memory').click();
    await h.click('#memory-topics', '上线通知');
    finish(entry('过期话题内容')); await pending;
    assert.equal(h.node('#memory-entry-title').textContent,'上线通知');
    assert.match(h.node('#memory-entries').textContent, /新话题内容/);
    assert.doesNotMatch(h.node('#memory-entries').textContent, /过期话题内容/);
  });

  test('topic details preserve decision evidence, historical changes, conflicts and their distinct authors', async () => {
    const decision = {id:'dec-17',content:'采用离线模式',time:'2026-01-01T00:00:00Z',user_ids:['current-user'],
      user_labels:{'current-user':'名字 <svg/onload=alert(1)>'},
      source:{quote:'<script>alert("current")</script>',message_id:'message-now',conversation_id:'conversation-now'},
      history:[{content:'之前使用联网模式',time:'legacy-time',user_ids:['old-user'],reason:'移动网络不稳定',
        source:{quote:'旧引文',message_id:'message-old'},change_source:{quote:'修改依据',conversation_id:'conversation-change'}}],
      conflicts:[{content:'需要实时同步', time:'conflict-time',user_ids:['conflict-user'],source:{quote:'冲突引文'}}]};
    const h = await harness(path => path.includes('/topics?') ? topics : page('entry_detail_list',[decision]));
    await h.start(); await h.click('#memory-topics','版本发布');
    const list = h.node('#memory-entries');
    for (const value of ['dec-17','采用离线模式','current-user','名字 <svg/onload=alert(1)>','<script>alert("current")</script>',
      'message-now','conversation-now','之前使用联网模式','legacy-time','old-user','移动网络不稳定','旧引文','message-old',
      '修改依据','conversation-change','需要实时同步','conflict-time','conflict-user','冲突引文']) assert.ok(list.textContent.includes(value), value);
    for (const label of ['决策历史','冲突记录','原始来源','变更来源']) assert.ok(list.querySelectorAll('summary').some(node => node.textContent.includes(label)),label);
    assert.deepEqual(list.querySelectorAll('svg,script,img'), []);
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
    setState(next) { state = next; }, setPage(next) { window.location.hash = '#' + next; }, openSession, renderSessions, renderAgents,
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
    context.testApp.setState(state); context.testApp.setPage('sessions'); context.testApp.renderSessions(false);
    const changeAgent = (value: string) => { node(agentSelector).value=value; node(agentSelector).listeners.change(); };
    const chooseProject = (root: string) => { const button=node('#trace-project-options').children.find(option=>option.text.includes(root)); assert.ok(button, `project option ${root}`); button.click(); };
    return { app: context.testApp, node, requests, state, changeAgent, chooseProject };
  }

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

  test('session info starts open and folds independently of the turn filter and title', async () => {
    const h = await harness();
    const session = h.state.sessions[0]!;
    const loading = h.app.openSession(session.id);
    h.requests[0]!.finish({ session, total: 2, groups: ['complete', 'incomplete'].map(captureStatus => ({
      captureStatus, traces: [{ message: { role: 'user', content: captureStatus } }],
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
    assert.deepEqual(turns.map(turn => turn.hidden), [false, true]);
    filter.value = 'all'; filter.listeners.change!();
    assert.deepEqual(turns.map(turn => turn.hidden), [false, false]);
    await toggle.click();
    assert.equal(metadata.hidden, false);
    assert.equal(filter.value, 'all');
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
    assert.equal(absent.querySelector('button')!.disabled, true);
    const old = await render('5.13.0', 'incompatible', true);
    assert.match(old.text, /不兼容.*升级到 5\.13\.1/);
    const [repair, uninstall] = old.querySelectorAll('button');
    assert.equal(repair!.disabled, true);
    assert.equal(uninstall!.disabled, false);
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
      h.requests.at(-1)!.finish([{ id: 'codex-cli', installed: true }, { id: 'qwenwork-cn', installed: false }]);
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(h.requests.at(-1)!.path, '/api/adapters/codex-cli/authorization');
      assert.equal(list.children.length, 2);
      assert.match(list.text, /正在检查授权/);
      assert.doesNotMatch(list.text, /接入已生效|待授权/);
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
    assert.doesNotMatch(list.text, /接入已生效/);
    assert.equal(list.querySelector('input'), input);
    assert.equal(input.value, 'custom-directory');
    const away = await render();
    h.app.setPage('sessions');
    away.auth.finish({status: 'active'});
    await away.done;
    assert.doesNotMatch(list.text, /接入已生效/);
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
