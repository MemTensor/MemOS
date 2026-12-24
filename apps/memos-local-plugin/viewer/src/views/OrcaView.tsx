import "../styles/tokens.css";
import "../styles/layout.css";
import "../styles/orca.css";
import { render } from "preact";
import { useState, useEffect } from "preact/hooks";
import { Icon } from "../components/Icon";
import type { Activity, ActivityPage } from "../../../adapters/orca/viewer";

// The local capability travels in the fragment, never in HTTP request URLs.
const token = location.hash.slice(1) || sessionStorage.getItem("orca-viewer");
if (location.hash) {
  history.replaceState(null, "", location.pathname);
  sessionStorage.setItem("orca-viewer", token ?? "");
}
const agents = ["claude", "codex", "opencode"] as const;
type Agent = (typeof agents)[number];
const names = { claude: "Claude Code", codex: "Codex", opencode: "OpenCode" };
const filters = {
  all: "全部",
  write: "写入",
  recall: "召回",
  cross: "跨 Agent",
  miss: "未命中",
  failed: "失败",
};
type Filter = keyof typeof filters;
const cross = (e: Activity) => e.sources.some((s) => s.agent && s.agent !== e.agent);
function mark(agent: Agent) {
  return (
    <span class={"mark " + agent} aria-hidden="true">
      {agent === "opencode" ? (
        <svg viewBox="0 0 24 24">
          <path fill="currentColor" fill-rule="evenodd" d="M3 2h18v20H3zM7 6v12h10V6z" />
          <path d="M9 10h8v8H9z" fill="currentColor" opacity=".35" />
        </svg>
      ) : agent === "codex" ? (
        <svg viewBox="0 0 24 24">
          <path
            d="m4 6 6 6-6 6m9-1h7"
            fill="none"
            stroke="currentColor"
            stroke-width="2.3"
            stroke-linecap="round"
            stroke-linejoin="round"
          />
        </svg>
      ) : (
        <svg viewBox="0 0 24 24">
          {Array.from({ length: 12 }, (_, i) => (
            <path
              key={i}
              transform={"rotate(" + 30 * i + " 12 12)"}
              d="M12 12 11 2"
              stroke="currentColor"
              stroke-width="2.2"
            />
          ))}
        </svg>
      )}
    </span>
  );
}
function date(at: number) {
  const d = new Date(at);
  return (
    <time dateTime={d.toISOString()} title={d.toLocaleString("zh-CN")}>
      {d.toTimeString().slice(0, 8)}
      <small>
        {d.getMonth() + 1} 月 {d.getDate()} 日
      </small>
    </time>
  );
}
function text(value: string | undefined, limit = 8192) {
  if (!value) return "—";
  return value.length > limit ? value.slice(0, limit) + "…（节选）" : value;
}
function Details({ event: e }: { event: Activity }) {
  return (
    <section class="detail">
      <div class="meta">
        <span>会话 {e.session}</span>
        {e.kind === "recall" ? (
          <span>
            候选 {e.candidates} 条 · 命中 {e.sources.length} 条 · {e.duration} ms
          </span>
        ) : (
          <span>{e.id.slice(6)}</span>
        )}
      </div>
      <strong>{e.kind === "write" ? "用户消息" : "检索问题"}</strong>
      <p>{text(e.prompt)}</p>
      {e.kind === "write" && (
        <>
          <strong>{names[e.agent]} 回复</strong>
          <p>{text(e.reply)}</p>
        </>
      )}
      {e.status === "miss" && <p>这次检索没有保留可召回的记忆。</p>}
      {e.status === "failed" && <p>检索失败或日志不完整，无法确认命中情况。</p>}
      {e.sources.map((s, i) => (
        <div class="source" key={i}>
          <div class="source-title">
            <strong>来源 {i + 1}</strong>
            {s.agent ? (
              <>
                {mark(s.agent)}
                {names[s.agent]}
              </>
            ) : (
              "来源不可用"
            )}
            {s.score !== undefined && <span>相关分 {s.score.toFixed(3)}</span>}
          </div>
          {s.prompt && <p>{text(s.prompt, 1024)}</p>}
          {s.reply && <p class="reply">{text(s.reply, 2048)}</p>}
          <small>{s.id}</small>
        </div>
      ))}
    </section>
  );
}

function OrcaView() {
  const [page, setPage] = useState<ActivityPage>();
  const [offset, setOffset] = useState(0);
  const [revision, refresh] = useState(0);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [dark, setDark] = useState(localStorage.getItem("theme") === "dark");
  const [selected, select] = useState<Agent | null>(null);
  const [filter, setFilter] = useState<Filter>("all");
  const [query, search] = useState("");
  const [opened, expand] = useState<string | null>(null);
  useEffect(() => {
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    localStorage.setItem("theme", dark ? "dark" : "light");
  }, [dark]);
  useEffect(() => {
    const ctrl = new AbortController();
    let loading = false;
    let version: string | null = null;
    async function load() {
      if (loading) return;
      loading = true;
      setBusy(true);
      try {
        const res = await fetch("/api/v1/orca/activity?offset=" + offset, {
          headers: {
            Authorization: "Bearer " + token,
            ...(version ? { "If-None-Match": version } : {}),
          },
          signal: ctrl.signal,
        });
        if (res.status === 304) {
          setError("");
          return;
        }
        if (!res.ok) throw new Error();
        const result: ActivityPage = await res.json();
        if (!ctrl.signal.aborted) {
          version = res.headers.get("etag");
          setPage(result);
          setError("");
          document.title = result.workspace + " · MemOS 记忆活动";
        }
      } catch {
        if (!ctrl.signal.aborted) setError("无法连接本地服务，请在对应工作区重新打开 Viewer。");
      } finally {
        loading = false;
        if (!ctrl.signal.aborted) setBusy(false);
      }
    }
    void load();
    // Orca may keep a worktree offscreen while another agent tab is active.
    const sync = () => {
      if (offset === 0) void load();
    };
    const timer = window.setInterval(sync, 5000);
    document.addEventListener("visibilitychange", sync);
    window.addEventListener("focus", sync);
    return () => {
      ctrl.abort();
      clearInterval(timer);
      document.removeEventListener("visibilitychange", sync);
      window.removeEventListener("focus", sync);
    };
  }, [offset, revision]);
  const events = page?.events ?? [];
  const filtered = events.filter((e) => {
    if (selected && e.agent !== selected) return false;
    if (
      filter === "cross" ? !cross(e) : filter !== "all" && filter !== e.kind && filter !== e.status
    )
      return false;
    return [
      e.session,
      e.id,
      e.prompt,
      e.reply,
      ...e.sources.flatMap((s) => [s.id, s.prompt, s.reply]),
    ]
      .join(" ")
      .toLowerCase()
      .includes(query.trim().toLowerCase());
  });
  const reset = () => {
    select(null);
    search("");
    setFilter("all");
    expand(null);
  };
  return (
    <>
      <header class="top">
        <div class="bound">
          <img src="/memos-logo.svg" width="27" height="27" alt="" />
          <b>MemOS</b>
          <span class="product">Local</span>
          <i>/</i>
          <strong>Orca</strong>
          <span class={"indicator" + (error ? " off" : "")}>
            <em />
            {error ? "已断开" : offset ? "历史记录" : page ? "自动更新" : "连接中"}
          </span>
          <button
            title="刷新记录"
            aria-label="刷新记录"
            disabled={busy}
            onClick={() => refresh((n) => n + 1)}
          >
            <Icon name="refresh-cw" size={16} />
          </button>
          <button title="切换主题" aria-label="切换主题" onClick={() => setDark(!dark)}>
            <Icon name={dark ? "sun" : "moon"} size={17} />
          </button>
        </div>
      </header>
      <main class="bound">
        <div class="heading">
          <h1>记忆活动</h1>
          <span class="project">
            <Icon name="folder-open" size={16} />
            {page?.workspace ?? "Orca"}
          </span>
        </div>
        {error && (
          <p class="error" role="alert">
            {error}
          </p>
        )}
        <section class="cards" aria-label="按 Agent 筛选">
          {agents.map((a) => {
            const own = events.filter((e) => e.agent === a);
            const reads = own.filter((e) => e.kind === "recall");
            const hits = reads.filter((e) => e.status === "hit");
            return (
              <button
                key={a}
                class="card"
                aria-pressed={selected === a}
                onClick={() => select(selected === a ? null : a)}
              >
                <span class="name">
                  {mark(a)}
                  {names[a]}
                  <span class="toggle">
                    {selected === a ? (
                      <Icon name="check" size={14} />
                    ) : (
                      <Icon name="filter" size={15} />
                    )}
                  </span>
                </span>
                <span class="stats">
                  <span>
                    记忆写入<b>{own.length - reads.length}</b>
                  </span>
                  <span title="命中的请求数 / 召回请求总数">
                    召回命中
                    <b>
                      {hits.length}
                      <small> / {reads.length}</small>
                    </b>
                  </span>
                  <span title="至少一条命中记忆来自另一位 Agent">
                    跨 Agent 命中<b>{hits.filter(cross).length}</b>
                  </span>
                </span>
              </button>
            );
          })}
        </section>
        <section class="log">
          <div class="tools">
            <div class="tabs">
              {(["all", "write", "recall", "cross", "miss", "failed"] as Filter[]).map((k) => (
                <button key={k} aria-pressed={filter === k} onClick={() => setFilter(k)}>
                  {filters[k]}
                </button>
              ))}
            </div>
            <label class="search">
              <Icon name="search" size={16} />
              <input
                type="search"
                placeholder="搜索内容或会话"
                aria-label="搜索内容或会话"
                value={query}
                onInput={(e) => search(e.currentTarget.value)}
              />
            </label>
          </div>
          <div class="row labels">
            <span>时间</span>
            <span>Agent</span>
            <span>操作</span>
            <span>记忆内容</span>
            <span>结果</span>
            <span />
          </div>
          {filtered.map((e) => {
            const open = opened === e.id;
            const sourceNames = [
              ...new Set(e.sources.map((s) => (s.agent ? names[s.agent] : "未知来源"))),
            ];
            return (
              <article key={e.id}>
                <button
                  class="row entry"
                  aria-expanded={open}
                  onClick={() => expand(open ? null : e.id)}
                >
                  {date(e.at)}
                  <span class="name">
                    {mark(e.agent)}
                    {names[e.agent]}
                  </span>
                  <span class={"badge " + e.kind}>
                    <Icon name={e.kind === "write" ? "database" : "search"} size={13} />
                    {e.kind === "write" ? "写入" : "召回"}
                  </span>
                  <span class="summary">
                    <span>{e.prompt}</span>
                    <small>
                      {e.kind === "write"
                        ? e.reply
                        : sourceNames.length
                          ? "来自 " + sourceNames.join(" · ")
                          : "候选 " + e.candidates + " 条"}
                    </small>
                  </span>
                  <span class={"result " + e.status}>
                    {e.status === "stored"
                      ? "已写入"
                      : e.status === "hit"
                        ? "命中 " + e.sources.length + " 条"
                        : e.status === "miss"
                          ? "未命中"
                          : "失败"}
                    {e.duration !== undefined && <small>{e.duration} ms</small>}
                  </span>
                  <Icon name={open ? "chevron-up" : "chevron-down"} size={15} />
                </button>
                {open && <Details event={e} />}
              </article>
            );
          })}
          {!filtered.length && (
            <div class="empty">
              <Icon name="database" size={24} />
              {!page
                ? "等待本地数据"
                : events.length
                  ? "没有符合筛选条件的记录"
                  : "当前工作区暂无记忆活动"}
            </div>
          )}
          <footer>
            <span>
              本页 {filtered.length} / {events.length} 条
            </span>
            {(selected || filter !== "all" || query) && <button onClick={reset}>清除筛选</button>}
            {(!!offset || page?.more) && (
              <>
                <button disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 100))}>
                  上一页
                </button>
                <button disabled={!page?.more} onClick={() => setOffset(offset + 100)}>
                  下一页
                </button>
              </>
            )}
          </footer>
        </section>
        <p class="note">
          <Icon name="shield" size={15} />
          本地只读 · 统计范围为本页记录。命中表示检索后保留了记忆，不能据此判断模型是否采用。
        </p>
      </main>
    </>
  );
}
render(<OrcaView />, document.getElementById("app")!);
