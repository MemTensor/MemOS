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


const page = (field: string, items: unknown[], current = 1, total = items.length) =>
  ({ [field]: items, current, size: 10, pages: Math.ceil(total / 10), total });
const topics = page('topic_detail_list', [
  {id:'topic_1', space_id:'space/a', space_name:'研发', project_roots:['/dev/first','/dev/second'], topic_name:'版本发布', topic_description:'发布说明', topic_summary:'发布摘要'},
  {id:'topic_2', space_id:'b', space_name:'运营', project_roots:[], topic_name:'上线通知', topic_summary:'上线摘要'},
]);
const entry = (label: string) => page('entry_detail_list', [{id:'entry',content:label,time:'2026-01-01T00:00:00Z'}]);
async function harness(handler: (path: string) => unknown) {
  const nodes = new Map<string, Element>(), requests: string[] = [];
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
    .replace(/^import .*?;\n/, '').replace(/\nreload\(\)\.catch\([\s\S]*$/, '');
  const context: any = {...view, document, Date, URLSearchParams, window:{location:{hash:'#memories'}, addEventListener(){}},
    fetch: async (path: string) => {
      requests.push(path);
      const data = path === '/api/config' ? {connectionConfigured:true} : path === '/api/health' ? {apiVersion:12} : await handler(path);
      return {ok: true, json: async () => data};
    }};
  runInNewContext(source + '\nglobalThis.start = reload;', context);
  const click = (selector: string, label: string) => {
    const target = node(selector).querySelectorAll('button').find(item => item.textContent.includes(label));
    assert.ok(target, label); return target.click();
  };
  return {start: context.start, node, requests, click, window: context.window};
}
test('all topics appear in one three-column table; only opening a topic loads entries and reveals the dialog', async () => {
  const h = await harness(path => {
    if (path.includes('/topics?')) return topics;
    assert.match(path, /topic_id=topic_1/);
    return entry(path.includes('type=timeline') ? '<script>进展</script>' : '决定发布');
  });
  await h.start();
  assert.deepEqual(h.requests, ['/api/health','/api/memories/topics?page=1&size=10']);
  assert.equal(h.node('#memory-dialog').open, false);
  const rows = h.node('#memory-topics').children;
  assert.deepEqual(rows.map(row => row.children.length), [3,3]);
  assert.equal(rows[0]!.children[0]!.textContent, '研发/dev/first/dev/second');
  assert.equal(rows[0]!.children[0]!.querySelectorAll('small').length, 2);
  assert.equal(rows[0]!.children[2]!.textContent, '发布说明');
  assert.equal(rows[1]!.children[0]!.textContent, '运营未绑定项目');
  assert.equal(rows[1]!.children[2]!.textContent, '上线摘要');
  const opener = rows[0]!.children[1]!.querySelector('button')!;
  await opener.click();
  assert.ok(h.node('#memory-dialog').open);
  assert.match(h.node('#memory-entries').textContent, /决定发布/);
  await h.click('#memory-types', '时间线');
  assert.match(h.node('#memory-entries').textContent, /<script>进展<\/script>/);
  assert.deepEqual(h.node('#memory-entries').querySelectorAll('script'), []);
  h.node('#close-memory').click();
  assert.equal(h.node('#memory-dialog').open, false);
  assert.ok(opener.focused);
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

test('topic pagination fetches the server page and refresh clamps a removed last page', async () => {
  let removeLast = false;
  const h = await harness(path => {
    if (path.includes('/entries?')) return entry('第二页决策');
    const second = path.includes('page=2');
    return page('topic_detail_list', second && removeLast ? [] : [{id: second ? 'topic_2' : 'topic_1', topic_name: second ? '后续计划' : '发布计划'}],
      second ? 2 : 1, removeLast ? 1 : 12);
  });
  await h.start(); await h.click('#memory-topic-pages', '下一页');
  await h.click('#memory-topics', '后续计划');
  assert.match(h.node('#memory-entries').textContent, /第二页决策/);
  h.node('#close-memory').click();
  removeLast = true; await h.node('#refresh').click();
  assert.match(h.node('#memory-topics').textContent, /发布计划/);
  assert.doesNotMatch(h.node('#memory-entries').textContent, /第二页决策/);
  assert.equal(h.node('#memory-dialog').open, false);
});

test('a pending entry request cannot update the viewer after navigation; an empty account stays empty', async () => {
  let finish: (body: unknown) => void = () => {};
  const h = await harness(path => path.includes('/topics?') ? topics :
    new Promise(resolve => {finish = resolve;}));
  await h.start();
  const pending = h.click('#memory-topics', '版本发布');
  h.window.location.hash = '#projects';
  finish(entry('过期数据')); await pending;
  assert.doesNotMatch(h.node('#memory-entries').textContent, /过期数据/);
  const empty = await harness(() => page('topic_detail_list', [])); await empty.start();
  assert.match(empty.node('#memory-topics').textContent, /暂无/);
  assert.ok(empty.requests.every(path => !path.includes('/entries?')));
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

test('experience cards and source fields retain nested values, zero, false and legacy scalar records; timeline shows members', async () => {
  const experience = {id:'exp-9',content:'发布前核对配置',user_ids:'legacy-user',task_intent:'稳定发布',lifecycle:'active',
    exp_status:'verified',confidence:0,version:3,card:{task_intent:'卡内意图',problem:'配置遗漏',technical_context:{env:'mixed-environment'},
    failed_shape:'忽略检查',principle:'先检查配置',validation:'通过样例',anchors:['/src/main.js',{line:29}]},
    sources:[{message_id:'message-exp',conversation_id:'conv-exp',role_id:'author-exp',chat_time:'missing-zone-time',
      content:'<img src=x onerror=alert(1)>',segment_id:'seg-exp',signal:'test-evidence',action:'confirm-evidence',
      quality_score:0,type:'snippet',role:'assistant',injected:false},'旧版文字来源']};
  const h = await harness(path => path.includes('/topics?') ? topics : page('entry_detail_list',
    path.includes('type=timeline') ? [{id:'timeline-1', content:'变更上线',chat_time:'legacy-timeline-time',user_ids:['u1','u2']}] :
    path.includes('type=experience') ? [experience, {content:'缺少卡片'}, {extra:{card:{problem:'旧格式卡片'},exp_status:'旧格式状态'}}, '旧版经验正文'] : []));
  await h.start(); await h.click('#memory-topics','版本发布'); await h.click('#memory-types','经验');
  const list = h.node('#memory-entries');
  for (const value of ['exp-9','legacy-user','稳定发布','active','verified','置信度0','版本3','卡内意图','配置遗漏','mixed-environment',
    '忽略检查','先检查配置','通过样例','/src/main.js','29','message-exp','conv-exp','author-exp','missing-zone-time',
    '<img src=x onerror=alert(1)>','seg-exp','test-evidence','confirm-evidence','质量评分0','snippet','assistant','false','旧版文字来源',
    '缺少卡片','旧格式卡片','旧格式状态','旧版经验正文']) assert.ok(list.textContent.includes(value), value);
  assert.doesNotMatch(list.textContent, /\[object Object\]|Invalid Date|undefined/);
  assert.deepEqual(list.querySelectorAll('img'), []);
  await h.click('#memory-types','时间线');
  for (const value of ['timeline-1','变更上线','legacy-timeline-time','u1','u2']) assert.ok(list.textContent.includes(value),value);
});
