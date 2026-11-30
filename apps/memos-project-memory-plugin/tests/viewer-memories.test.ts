import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';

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

async function harness() {
  const nodes = new Map<string, Element>(), requests: string[] = [];
  const node = (selector: string) => {
    if (!nodes.has(selector)) nodes.set(selector, new Element(selector === '#memory-project' ? 'select' : 'div'));
    return nodes.get(selector)!;
  };
  const document = {
    querySelector: node, querySelectorAll: (selector: string) => selector === '.memory-topic' ? node('#memory-list').querySelectorAll(selector) : [], createElement: (tag: string) => new Element(tag),
    createElementNS: (_ns: string, tag: string) => new Element(tag), addEventListener() {},
    body: new Element('body'), activeElement: new Element('button'),
  };
  (globalThis as any).document = document;
  // @ts-expect-error viewer intentionally uses plain browser JavaScript
  const view = await import('../viewer/view.js');
  const source = (await readFile(new URL('../viewer/app.js', import.meta.url), 'utf8'))
    .replace(/^import .*?;\n/, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
  const context: any = {
    ...view, document, Date, window: { location: { hash: '#memories' }, scrollTo() {}, addEventListener() {} },
    fetch: async (path: string) => { requests.push(path); throw new Error('Memory examples must not request backend data'); },
  };
  runInNewContext(source + `\nglobalThis.app = {
    reload, renderMemories, openMemoryDetail,
    get records() { return memories; }, get page() { return memoryPage; },
    setRecords(next) { memories = next; renderMemories(); },
    setLoader(next) { loadMemories = next; },
    navigate(name) { window.location.hash = '#' + name; reloadRequest++; clearNotices(); },
    pageName,
    trackOtherRefresh() {
      const calls = [];
      loadProjectOptions = async refresh => { calls.push('projects:' + refresh); };
      reload = async () => { calls.push('reload'); };
      openSession = async (id, page) => { calls.push('session:' + id + ':' + page); };
      selectedSession = 'selected-session'; tracePage = 3;
      return calls;
    }
  };`, context);
  const search = (value: string) => { node('#memory-search').value = value; return node('#memory-search').listeners.input!(); };
  const select = (value: string) => { node('#memory-project').value = value; return node('#memory-project').listeners.change!(); };
  return { app: context.app, node, requests, document, search, select };
}

const records = () => Array.from({ length: 10 }, (_, index) => ({
  projectId: index < 9 ? 'project-a' : 'project-b', projectName: index < 9 ? '项目甲' : '项目乙',
  memoryId: `memory-${index}`, topic: `话题 ${index}`, content: `正文 ${index}\n第二段`, createdAt: '2026-11-30T10:07:00+08:00',
}));

test('memory examples load without backend requests and search, project selection and pagination stay local', async () => {
  const h = await harness(); await h.app.reload();
  assert.equal(h.app.pageName(), 'memories');
  assert.ok(h.app.records.length >= 10);
  assert.equal(h.node('#memory-list').children.length, 8);
  assert.deepEqual(h.requests, []);
  h.app.setRecords(records());
  await h.search('项目乙'); assert.match(h.node('#memory-list').textContent, /话题 9/); assert.doesNotMatch(h.node('#memory-list').textContent, /话题 0/);
  await h.search('project-b'); assert.match(h.node('#memory-list').textContent, /话题 9/);
  await h.search('话题 3'); assert.match(h.node('#memory-list').textContent, /话题 3/); assert.doesNotMatch(h.node('#memory-list').textContent, /话题 4/);
  await h.search(''); await h.select('project-a');
  const next = h.node('#memory-pagination').querySelectorAll('button').find(button => button.textContent.includes('下一页'));
  assert.ok(next); await next.click();
  assert.equal(h.app.page, 2); assert.match(h.node('#memory-list').textContent, /话题 8/); assert.doesNotMatch(h.node('#memory-list').textContent, /话题 9/);
  await h.search('不存在的记忆'); assert.match(h.node('#memory-list').textContent, /暂无|没有/);
  assert.deepEqual(h.requests, []);
});

test('memory details render complete untrusted text read-only and restore the trigger on close', async () => {
  const h = await harness();
  const item = { ...records()[0]!, topic: '<script>topic</script>', content: '<img src=x onerror=alert(1)>\n' + '完整正文'.repeat(100) };
  h.app.setRecords([item]);
  const trigger = h.node('#memory-list').querySelectorAll('button')[0]!; assert.ok(trigger); h.document.activeElement = trigger;
  await trigger.click();
  assert.equal(h.node('#memory-dialog').open, true);
  const detail = h.node('#memory-detail');
  for (const value of [item.projectId, item.projectName, item.memoryId, item.topic, item.content]) assert.ok(detail.textContent.includes(value), value);
  assert.doesNotMatch(detail.textContent, /记忆版本|记忆类型|更新时间|记忆来源/);
  assert.equal(detail.querySelectorAll('input,textarea,[contenteditable],script,img').length, 0);
  await h.node('#close-memory').click();
  assert.equal(h.node('#memory-dialog').open, false);
  assert.equal(trigger.focused, true);
});

test('refresh replaces examples, preserves filters, updates open details and closes removed records', async () => {
  const h = await harness(); h.app.setRecords(records());
  await h.select('project-a'); await h.search('话题');
  await h.node('#memory-pagination').querySelectorAll('button').find(button => button.textContent.includes('下一页'))!.click();
  assert.equal(h.app.page, 2); h.app.openMemoryDetail('memory-8');
  h.app.setLoader(async () => [{ ...records()[8], content: '刷新后的正文' }]);
  await h.node('#refresh').click();
  assert.equal(h.app.records.length, 1); assert.equal(h.app.page, 1);
  assert.equal(h.node('#memory-project').value, 'project-a'); assert.equal(h.node('#memory-search').value, '话题');
  assert.equal(h.node('#memory-dialog').open, true); assert.match(h.node('#memory-detail').textContent, /刷新后的正文/);
  assert.match(h.node('#notice').textContent, /示例.*刷新/);
  h.app.setLoader(async () => []); await h.node('#refresh').click();
  assert.equal(h.app.records.length, 0); assert.equal(h.node('#memory-dialog').open, false);
  assert.match(h.node('#notice').textContent, /已不在当前列表/);
  assert.deepEqual(h.requests, []);
});

test('refresh failure retains the current list and disables repeated clicks while pending', async () => {
  const h = await harness(); h.app.setRecords(records());
  let reject: (error: Error) => void = () => {}; let loads = 0;
  h.app.setLoader(() => { loads++; return new Promise((_resolve, fail) => { reject = fail; }); });
  const original = h.node('#memory-list').textContent;
  const pending = h.node('#refresh').click();
  assert.equal(h.node('#refresh').disabled, true); assert.match(h.node('#refresh-label').textContent, /刷新中/);
  await h.node('#refresh').click(); assert.equal(loads, 1);
  reject(new Error('示例加载失败')); await pending;
  assert.equal(h.node('#memory-list').textContent, original);
  assert.equal(h.app.records.length, 10); assert.equal(h.node('#refresh').disabled, false);
  assert.equal(h.node('#refresh-label').textContent, '刷新'); assert.match(h.node('#notice').textContent, /示例加载失败/);
  assert.deepEqual(h.requests, []);
});

test('a refresh completing after navigation cannot replace the page or report stale success', async () => {
  const h = await harness(); h.app.setRecords(records());
  let finish: (value: unknown[]) => void = () => {};
  h.app.setLoader(() => new Promise(resolve => { finish = resolve; }));
  const pending = h.node('#refresh').click();
  h.app.navigate('projects'); finish([]); await pending;
  assert.equal(h.app.records.length, 10); assert.equal(h.node('#notice').hidden, true);
  assert.equal(h.node('#refresh').disabled, false);
});


test('initial example loading cannot render after the user switches pages', async () => {
  const h = await harness();
  let finish: (value: unknown[]) => void = () => {};
  h.app.setLoader(() => new Promise(resolve => { finish = resolve; }));
  const pending = h.app.reload();
  h.app.navigate('projects'); h.node('#page-title').textContent = '项目与空间';
  finish(records()); await pending;
  assert.equal(h.app.records, undefined);
  assert.equal(h.node('#memory-list').children.length, 0);
  assert.equal(h.node('#page-title').textContent, '项目与空间');
  assert.deepEqual(h.requests, []);
});

test('shared refresh preserves the project and selected-session refresh paths', async () => {
  const h = await harness(), calls = h.app.trackOtherRefresh();
  h.app.setLoader(() => { throw new Error('Other pages must not load memory examples'); });
  h.app.navigate('projects'); await h.node('#refresh').click();
  assert.deepEqual([...calls], ['projects:true', 'reload']);
  calls.length = 0;
  h.app.navigate('sessions'); await h.node('#refresh').click();
  assert.deepEqual([...calls], ['reload', 'session:selected-session:3']);
  assert.equal(h.node('#refresh').disabled, false);
});
