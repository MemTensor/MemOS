const pageSize = 10;
const windowSize = 3;

// Only the head of the Space window may append rows. Later reads can finish
// out of order, but cannot move the cursor or delay an already full page.
export class TopicPager {
  #spaces;
  #read;
  #rows = [];
  #index = 0;
  #ids = new Set();
  #total;
  #pending = new Map();
  #active;
  #prefetched = 0;
  #stopped = false;

  constructor(spaces, read) {
    this.#spaces = spaces;
    this.#read = read;
  }

  stop() {
    this.#stopped = true;
    this.#pending.clear();
  }

  page(current) {
    const end = current * pageSize;
    const done = this.#index === this.#spaces.length;
    const remaining = (this.#total ?? 0) - this.#ids.size;
    return {
      current, size: pageSize, checked: this.#index,
      topic_detail_list: this.#rows.slice(end - pageSize, end),
      hasNext: this.#rows.length + remaining > end,
      ...(done ? { total: this.#rows.length, pages: Math.ceil(this.#rows.length / pageSize) } : {}),
    };
  }

  async load(page, onProgress) {
    if (this.#stopped || this.#rows.length >= page * pageSize || this.#index === this.#spaces.length) return;
    if (this.#active) {
      const task = this.#active;
      if (page > task.page) {
        await task.promise;
        return this.load(page, onProgress);
      }
      task.foreground = true;
      if (onProgress) task.onProgress = onProgress;
      return task.promise;
    }
    return this.#start({ page, foreground: true, onProgress });
  }

  async prefetch(page) {
    if (this.#stopped || this.#active || page <= this.#prefetched) return;
    this.#prefetched = page;
    return this.#start({ page, foreground: false });
  }

  #start(task) {
    this.#active = task;
    task.promise = this.#fill(task).finally(() => { this.#active = undefined; });
    return task.promise;
  }

  #schedule(needed) {
    const remaining = (this.#total ?? 0) - this.#ids.size;
    const width = remaining >= needed ? 1 : windowSize;
    const end = Math.min(this.#index + width, this.#spaces.length);
    for (let i = this.#index; i < end; i++) {
      if (this.#pending.has(i)) continue;
      const page = i === this.#index ? this.#ids.size / pageSize + 1 : 1;
      this.#pending.set(i, this.#fetch(this.#spaces[i].space_id, page));
    }
  }

  // Capture failures even for speculative requests that nobody is awaiting yet.
  async #fetch(spaceId, cloudPage) {
    try {
      return { data: await this.#read(spaceId, cloudPage, pageSize) };
    } catch (error) {
      return { error: Object.assign(error, { spaceId, cloudPage }) };
    }
  }

  async #fill(task) {
    const end = task.page * pageSize;
    let needsWindow = !this.#pending.has(this.#index);
    while (!this.#stopped && this.#index < this.#spaces.length && this.#rows.length < end) {
      // Background work gets one window. A click can promote it in place.
      if (task.foreground || needsWindow) this.#schedule(end - this.#rows.length);
      needsWindow = false;
      const pending = this.#pending.get(this.#index);
      if (!pending) break;
      const { data, error } = await pending;
      if (this.#stopped) return;
      this.#pending.delete(this.#index);
      if (error) throw error;
      this.#append(data);
      task.onProgress?.();
    }
  }

  #append({ total, topic_detail_list: rows }) {
    const space = this.#spaces[this.#index];
    const ids = rows.map(row => row.id || row.topic_id);
    if ((this.#total !== undefined && this.#total !== total)
        || rows.length !== Math.min(pageSize, total - this.#ids.size)
        || new Set(ids).size !== ids.length || ids.some(id => !id || this.#ids.has(id))) {
      throw Object.assign(new Error('The cloud Topic list changed; refresh before retrying'),
        { code: 'TOPICS_CHANGED', spaceId: space.space_id, cloudPage: this.#ids.size / pageSize + 1 });
    }
    this.#rows.push(...rows.map(row => ({ ...row, ...space })));
    for (const id of ids) this.#ids.add(id);
    this.#total = total;
    if (this.#ids.size === total) {
      this.#index++;
      this.#ids.clear();
      this.#total = undefined;
    }
  }
}
