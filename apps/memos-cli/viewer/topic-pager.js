const pageSize = 10;
const windowSize = 3;
const readsPerAction = 9;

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
  #failed = new Set();
  #active;
  #stopped = false;

  constructor(spaces, read, progress) {
    this.#spaces = spaces;
    this.#read = read;
    if (progress) {
      this.#rows = progress.rows;
      this.#index = progress.index;
      this.#ids = progress.ids;
      this.#total = progress.total;
    }
  }

  stop() {
    this.#stopped = true;
    this.#pending.clear();
    this.#failed.clear();
    // Only committed rows and the cursor travel to the next verified view.
    return { rows: this.#rows, index: this.#index, ids: this.#ids, total: this.#total };
  }

  page(current) {
    const end = current * pageSize;
    const done = this.#index === this.#spaces.length;
    const remaining = (this.#total ?? 0) - this.#ids.size;
    return {
      current, size: pageSize, loaded: this.#rows.length, spaceCount: this.#spaces.length,
      checked: this.#index + (this.#total === undefined ? 0 : 1),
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
      if (onProgress) task.onProgress = onProgress;
      return task.promise;
    }
    // Retry all failures in this window without repeating successful reads.
    for (const index of this.#failed) this.#pending.delete(index);
    this.#failed.clear();
    const task = { page, onProgress, remaining: readsPerAction };
    this.#active = task;
    task.promise = this.#fill(task).finally(() => { this.#active = undefined; });
    return task.promise;
  }

  #schedule(task, needed) {
    const remaining = (this.#total ?? 0) - this.#ids.size;
    const width = remaining >= needed ? 1 : windowSize;
    const end = Math.min(this.#index + width, this.#spaces.length);
    for (let i = this.#index; i < end && task.remaining; i++) {
      if (this.#pending.has(i)) continue;
      const page = i === this.#index ? this.#ids.size / pageSize + 1 : 1;
      task.remaining--;
      this.#pending.set(i, this.#fetch(i, page));
    }
  }

  // Capture failures even for speculative requests that nobody is awaiting yet.
  async #fetch(index, cloudPage) {
    const spaceId = this.#spaces[index].space_id;
    try {
      return { data: await this.#read(spaceId, cloudPage, pageSize) };
    } catch (error) {
      if (!this.#stopped) this.#failed.add(index);
      return { error: Object.assign(error, { spaceId, cloudPage }) };
    }
  }

  async #fill(task) {
    const end = task.page * pageSize;
    while (!this.#stopped && this.#index < this.#spaces.length && this.#rows.length < end) {
      // Consume the current window before opening another. An unfinished page
      // resumes at the same cursor only when the user asks to continue.
      if (!this.#pending.has(this.#index)) this.#schedule(task, end - this.#rows.length);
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
    if (!Number.isSafeInteger(total) || total < 0 || (this.#total !== undefined && this.#total !== total)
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
