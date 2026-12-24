import { execFile, execFileSync } from "node:child_process";

type Input = {
  hook_event_name: "UserPromptSubmit" | "Stop";
  session_id: string;
  prompt_id: string;
  prompt?: string;
  last_assistant_message?: string;
};
type Part = {
  type: string;
  id?: string;
  sessionID?: string;
  messageID?: string;
  text?: string;
  synthetic?: boolean;
  ignored?: boolean;
};
type Info = {
  id: string;
  sessionID?: string;
  role?: string;
  parentID?: string;
  time?: { completed?: number };
  finish?: string;
  error?: unknown;
};
type Event = { type: string; properties: { info?: Info; sessionID?: string; part?: Part } };
type Pending = {
  id: string;
  context?: string;
  at: number;
  messages: Map<string, Map<string, string>>;
};

function userText(parts: Part[]) {
  const text = parts
    .filter((p) => p.type === "text" && !p.synthetic && !p.ignored)
    .map((p) => p.text ?? "")
    .join("\n")
    .trim();
  // Memmy can run first and wrap the user message. Do not recapture its history.
  return (
    text
      .match(
        /^<memmy_memory_context\b[^>]*>[\s\S]*?<\/memmy_memory_context>\s*<current_user_request>([\s\S]*?)<\/current_user_request>$/,
      )?.[1]
      .trim() ?? text
  );
}

export function openCodeHooks(send: (input: Input) => Promise<string | undefined>) {
  const pending = new Map<string, Pending>();
  const children = new Set<string>();
  return {
    "chat.message": async (
      input: { sessionID: string; messageID?: string },
      output: { message: { id: string }; parts: Part[] },
    ) => {
      const session = input.sessionID,
        id = output.message.id || input.messageID;
      if (!session || !id || children.has(session) || pending.get(session)?.id === id) return;
      const now = Date.now();
      for (const [key, turn] of pending) if (now - turn.at > 3600000) pending.delete(key);
      pending.delete(session);
      const prompt = userText(output.parts);
      if (!prompt) return;
      const turn: Pending = { id, at: now, messages: new Map() };
      pending.set(session, turn);
      turn.context = await send({
        hook_event_name: "UserPromptSubmit",
        session_id: session,
        prompt_id: id,
        prompt,
      }).catch(() => undefined);
    },
    // Only the model-facing copy of the current user message receives context.
    "experimental.chat.messages.transform": async (
      _: unknown,
      output: { messages: { info: Info; parts: Part[] }[] },
    ) => {
      const last = output.messages
        .slice()
        .reverse()
        .find((m) => m.info.role === "user");
      if (!last?.info.sessionID) return;
      const turn = pending.get(last.info.sessionID);
      if (!turn?.context || turn.id !== last.info.id) return;
      const index = last.parts.findIndex((p) => p.type === "text" && !p.synthetic && !p.ignored);
      if (index < 0) return;
      const part = last.parts[index];
      if (!part.text || part.text.endsWith(turn.context)) return;
      last.parts[index] = { ...part, text: part.text + "\n\n" + turn.context };
    },
    event: async ({ event }: { event: Event }) => {
      const { info, part, sessionID } = event.properties;
      if (event.type === "session.created" && info?.parentID) {
        children.add(info.id);
        return;
      }
      const sid = sessionID || info?.sessionID || part?.sessionID || info?.id;
      if (!sid) return;
      if (
        event.type === "session.deleted" ||
        event.type === "session.error" ||
        event.type === "session.idle"
      ) {
        pending.delete(sid);
        if (event.type === "session.deleted") children.delete(sid);
        return;
      }
      const turn = pending.get(sid);
      if (!turn) return;
      if (
        event.type === "message.part.updated" &&
        part?.type === "text" &&
        part.messageID &&
        part.id &&
        part.messageID !== turn.id &&
        !part.synthetic &&
        !part.ignored
      ) {
        const parts = turn.messages.get(part.messageID) ?? new Map<string, string>();
        parts.set(part.id, part.text ?? "");
        turn.messages.set(part.messageID, parts);
      }
      if (
        event.type !== "message.updated" ||
        info?.role !== "assistant" ||
        info.parentID !== turn.id ||
        !info.time?.completed
      )
        return;
      const parts = turn.messages.get(info.id);
      turn.messages.delete(info.id);
      if (info.error || info.finish !== "stop" || !parts) return;
      const answer = [...parts.values()].join("\n").trim();
      if (!answer) return;
      pending.delete(sid);
      await send({
        hook_event_name: "Stop",
        session_id: sid,
        prompt_id: turn.id,
        last_assistant_message: answer,
      }).catch(() => undefined);
    },
  };
}

function transport(
  ctx: { directory: string },
  node: string,
  script: string,
  base: string,
  env = process.env,
) {
  return async (input: Input) => {
    const data = JSON.stringify(input);
    if (Buffer.byteLength(data) > 512 * 1024) return;
    const args = [script, "hook", "opencode", "--auto"];
    const options = {
      cwd: ctx.directory,
      maxBuffer: 65536,
      env: { ...env, MEMOS_ORCA_HOME: base },
    };
    // A one-shot terminal process can exit before an async child consumes
    // stdin. Only Stop needs this brief flush. Native Chat stays asynchronous.
    if (
      input.hook_event_name === "Stop" &&
      env.ORCA_PANE_KEY &&
      env.ORCA_STRUCTURED_SESSION !== "1"
    ) {
      try {
        execFileSync(node, args, { ...options, input: data, timeout: 2000, stdio: "pipe" });
      } catch {
        // Missing or slow workers must not prevent the host from exiting.
      }
      return;
    }
    return new Promise<string | undefined>((resolve) => {
      const child = execFile(node, args, { ...options, timeout: 14000 }, (error, stdout) => {
        if (error || !stdout) return resolve(undefined);
        try {
          const value = JSON.parse(stdout).hookSpecificOutput?.additionalContext;
          resolve(typeof value === "string" ? value : undefined);
        } catch {
          resolve(undefined);
        }
      });
      child.stdin?.on("error", () => resolve(undefined));
      child.stdin?.end(data);
    });
  };
}

export async function openCodePlugin(
  ctx: { directory: string },
  node: string,
  script: string,
  base: string,
  env = process.env,
) {
  if (!ctx.directory || (!env.ORCA_PANE_KEY && env.ORCA_STRUCTURED_SESSION !== "1")) return {};
  return openCodeHooks(transport(ctx, node, script, base, env));
}

type Registration = { dispose: () => void | Promise<void> };
type SessionEvent = {
  type: string;
  data: {
    sessionID: string;
    assistantMessageID?: string;
    ordinal?: number;
    text?: string;
    finish?: string;
  };
};
type SessionContext = {
  session: {
    get: (key: { sessionID: string }) => Promise<{ parentID?: string }>;
    hook(
      name: "prompt",
      fn: (event: {
        sessionID: string;
        messageID: string;
        prompt: { text: string };
      }) => Promise<void>,
    ): Promise<Registration>;
    hook(
      name: "context",
      fn: (event: { sessionID: string; system: { text: string; type: string }[] }) => Promise<void>,
    ): Promise<Registration>;
  };
  event: { subscribe: (opts: { signal: AbortSignal }) => AsyncIterable<SessionEvent> };
};
export async function setupV2(ctx: SessionContext, send: ReturnType<typeof transport>) {
  const turns = new Map<
    string,
    { id: string; context?: string; step?: string; parts: Map<number, string>; at: number }
  >();
  const controller = new AbortController();
  const registrations: Registration[] = [];
  const close = async () => {
    controller.abort();
    await Promise.allSettled(registrations.map(async (h) => h.dispose()));
  };
  try {
    registrations.push(
      await ctx.session.hook("prompt", async ({ sessionID: sid, messageID: id, prompt }) => {
        if (!sid || !id || turns.get(sid)?.id === id) return;
        const at = Date.now();
        for (const [key, turn] of turns) if (at - turn.at > 3600000) turns.delete(key);
        turns.delete(sid);
        const text = userText([{ type: "text", text: prompt?.text }]);
        if (!text) return;
        const session = await ctx.session.get({ sessionID: sid }).catch(() => null);
        if (!session || session.parentID) return;
        const turn = {
          id,
          at,
          parts: new Map<number, string>(),
          context: undefined as string | undefined,
        };
        turns.set(sid, turn);
        turn.context = await send({
          hook_event_name: "UserPromptSubmit",
          session_id: sid,
          prompt_id: id,
          prompt: text,
        }).catch(() => undefined);
      }),
    );
    registrations.push(
      await ctx.session.hook("context", async ({ sessionID, system }) => {
        const text = turns.get(sessionID)?.context;
        if (text && Array.isArray(system) && !system.some((part) => part.text === text))
          system.push({ type: "text", text });
      }),
    );
  } catch (err) {
    await close();
    throw err;
  }
  // OpenCode 2 streams several steps per turn. Only the final successful
  // assistant step can be committed, never tool output or partial deltas.
  const events = (async () => {
    for await (const { type, data } of ctx.event.subscribe({ signal: controller.signal })) {
      if (controller.signal.aborted) break;
      const sid = data?.sessionID;
      const turn = turns.get(sid);
      if (!turn) continue;
      if (type === "session.step.started") {
        turn.step = data.assistantMessageID;
        turn.parts.clear();
      } else if (
        type === "session.text.ended" &&
        data.assistantMessageID === turn.step &&
        typeof data.text === "string"
      ) {
        turn.parts.set(data.ordinal ?? 0, data.text);
      } else if (type === "session.step.ended" && data.finish !== "stop") {
        turn.parts.clear();
      } else if (type === "session.execution.succeeded") {
        turns.delete(sid);
        const text = [...turn.parts.entries()]
          .sort(([a], [b]) => a - b)
          .map(([, s]) => s)
          .join("\n")
          .trim();
        if (text)
          await send({
            hook_event_name: "Stop",
            session_id: sid,
            prompt_id: turn.id,
            last_assistant_message: text,
          }).catch(() => undefined);
      } else if (
        ["session.execution.failed", "session.execution.interrupted", "session.deleted"].includes(
          type,
        )
      )
        turns.delete(sid);
    }
  })().catch(() => turns.clear());
  return async () => {
    await close();
    await events;
    turns.clear();
  };
}
export async function openCode2Plugin(
  ctx: SessionContext & { location: { directory: string } },
  node: string,
  script: string,
  base: string,
  env = process.env,
) {
  if (
    !ctx.session?.hook ||
    !ctx.event?.subscribe ||
    !ctx.location?.directory ||
    (!env.ORCA_PANE_KEY && env.ORCA_STRUCTURED_SESSION !== "1")
  )
    return;
  return setupV2(ctx, transport(ctx.location, node, script, base, env));
}
