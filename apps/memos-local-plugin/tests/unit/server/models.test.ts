import { EventEmitter } from "node:events";
import { afterEach, describe, expect, it, vi } from "vitest";

import * as auth from "../../../core/llm/chatgpt-auth.js";
import { registerConfigRoutes } from "../../../server/routes/config.js";
import { probeLocalEmbedding, registerModelsRoutes } from "../../../server/routes/models.js";
import { Routes, type RouteContext } from "../../../server/routes/registry.js";
import type { ServerDeps } from "../../../server/types.js";

describe("ChatGPT settings", () => {
  afterEach(() => vi.restoreAllMocks());

  const patchConfig = vi.fn();
  const grant = {
    file: "private-path", subject: "private-subject", email: "private-email",
    scopes: [auth.REQUIRED_PLAN_SCOPE], expiresAt: 12345, newRegistration: true,
  };
  function context(body: unknown, origin = "http://127.0.0.1:18801", address = "127.0.0.1") {
    return {
      body: Buffer.from(JSON.stringify(body)),
      req: {
        headers: { host: "127.0.0.1:18801", origin, "content-type": "application/json" },
        socket: { remoteAddress: address },
      },
      res: Object.assign(new EventEmitter(), { writeHead: vi.fn(), end: vi.fn() }),
    } as unknown as RouteContext;
  }
  function routes(skillFile = "skill-file") {
    const deps = { core: {
      getConfig: async () => ({
        llm: { chatgpt: { tokenFile: "main-file" } },
        skillEvolver: { chatgpt: { tokenFile: skillFile } },
      }),
      patchConfig,
    } } as unknown as ServerDeps;
    const routes = new Routes();
    registerModelsRoutes(routes, deps);
    registerConfigRoutes(routes, deps);
    return routes;
  }

  it.each([["summarizer", "main-file"], ["skillEvolver", "skill-file"]])(
    "signs in %s using only the server-selected file and returns no private fields", async (type, file) => {
      const signIn = vi.spyOn(auth, "runLogin").mockResolvedValue(grant);
      const login = routes().getExact("POST /api/v1/models/chatgpt/login")!;
      const result = await login(context({ type }));
      expect(result).toEqual({ ok: true, newRegistration: true });
      expect(signIn).toHaveBeenCalledWith(expect.objectContaining({
        file, print: expect.any(Function), signal: expect.any(AbortSignal), requirePlanScope: true,
      }));
    },
  );

  it("reads status without refreshing tokens or exposing account data", async () => {
    const describe = vi.spyOn(auth, "describeCredentials").mockResolvedValue({ ...grant, signedIn: true, planScope: true });
    const status = routes().getExact("POST /api/v1/models/chatgpt/status")!;
    expect(await status(context({ type: "skillEvolver" }))).toEqual({ signedIn: true });
    expect(describe).toHaveBeenCalledWith("skill-file");
    describe.mockResolvedValue({ signedIn: true, planScope: false });
    expect(await status(context({ type: "summarizer" }))).toEqual({ signedIn: false });
  });

  it.each([["summarizer", "main-file"], ["skillEvolver", "skill-file"]])(
    "lists %s models in server order, preserving IDs and returning only display fields", async (type, file) => {
      const token = vi.spyOn(auth, "getAccessToken").mockResolvedValue({ accessToken: "synthetic", expiresAt: 1 });
      const fetchModels = vi.spyOn(auth, "fetchChatGptModels").mockResolvedValue(Response.json({
        models: [
          { slug: "Model-B", visibility: "list", display_name: "B", private: "private" },
          { slug: "hidden", visibility: "hide" },
          { slug: "unlisted" },
          { slug: "Model-B", visibility: "list" },
          { slug: "model-a", visibility: "list", display_name: { invalid: true } },
        ],
      }));
      const list = routes().getExact("POST /api/v1/models/chatgpt/list")!;
      expect(await list(context({ type }))).toEqual({
        ok: true, models: [{ slug: "Model-B", displayName: "B" }, { slug: "model-a" }],
      });
      expect(token).toHaveBeenCalledWith({ file });
      expect(fetchModels).toHaveBeenCalledWith("synthetic", expect.any(Function), expect.any(AbortSignal));
    },
  );

  it("coalesces concurrent model lists for a shared sign-in only", async () => {
    vi.spyOn(auth, "getAccessToken").mockResolvedValue({ accessToken: "synthetic", expiresAt: 1 });
    const fetchModels = vi.spyOn(auth, "fetchChatGptModels").mockImplementation(async () => Response.json({ models: [] }));
    for (const file of ["main-file", "skill-file"]) {
      const list = routes(file).getExact("POST /api/v1/models/chatgpt/list")!;
      const results = await Promise.all(["summarizer", "skillEvolver"].map((type) => list(context({ type }))));
      expect(results).toEqual([{ ok: true, models: [] }, { ok: true, models: [] }]);
      expect(fetchModels).toHaveBeenCalledTimes(file === "main-file" ? 1 : 2);
      fetchModels.mockClear();
      await list(context({ type: "summarizer" }));
      expect(fetchModels).toHaveBeenCalledOnce();
      fetchModels.mockClear();
    }
  });

  it("refreshes once on a 401 during discovery and handles plain OpenAI model IDs", async () => {
    const token = vi.spyOn(auth, "getAccessToken")
      .mockResolvedValueOnce({ accessToken: "stale", expiresAt: 1 })
      .mockResolvedValueOnce({ accessToken: "rotated", expiresAt: 2 });
    const fetchModels = vi.spyOn(auth, "fetchChatGptModels")
      .mockResolvedValueOnce(new Response(null, { status: 401 }))
      .mockResolvedValueOnce(Response.json({ data: [{ id: "exact-ID" }] }));
    const list = routes().getExact("POST /api/v1/models/chatgpt/list")!;
    expect(await list(context({ type: "summarizer" }))).toEqual({ ok: true, models: [{ slug: "exact-ID" }] });
    expect(token).toHaveBeenLastCalledWith({ file: "main-file", force: true, staleAccessToken: "stale" });
    expect(fetchModels.mock.calls.map(([token]) => token)).toEqual(["stale", "rotated"]);
  });

  it("rejects remote or user-supplied credentials and never leaks discovery failures", async () => {
    const getToken = vi.spyOn(auth, "getAccessToken").mockRejectedValueOnce(
      new auth.ChatGptAuthError("not_signed_in", "private-path"),
    ).mockResolvedValue({ accessToken: "synthetic", expiresAt: 1 });
    const fetchModels = vi.spyOn(auth, "fetchChatGptModels").mockRejectedValue(new Error("private-details"));
    const list = routes().getExact("POST /api/v1/models/chatgpt/list")!;
    for (const ctx of [context({ type: "summarizer", tokenFile: "other" }), context({ type: "summarizer" }, "https://other.test")]) {
      await list(ctx);
      expect(ctx.res.writeHead).toHaveBeenCalled();
    }
    expect(getToken).not.toHaveBeenCalled();
    expect(await list(context({ type: "summarizer" }))).toEqual({ ok: false, reason: "sign_in" });
    expect(fetchModels).not.toHaveBeenCalled();
    expect(await list(context({ type: "skillEvolver" }))).toEqual({ ok: false, reason: "unavailable" });
  });

  it("rejects cross-origin, remote, non-JSON and invalid login attempts before opening a browser", async () => {
    const signIn = vi.spyOn(auth, "runLogin").mockResolvedValue(grant);
    const login = routes().getExact("POST /api/v1/models/chatgpt/login")!;
    const payload = { type: "summarizer" };
    const form = context(payload);
    form.req.headers["content-type"] = "text/plain";
    const rebound = context(payload, "http://other.test");
    rebound.req.headers.host = "other.test";
    for (const ctx of [
      context(payload, "https://other.test"), context(payload, undefined, "192.0.2.1"), form, rebound,
      context({ type: "embedding" }), context({ ...payload, tokenFile: "untrusted" }), context(null),
    ]) {
      await login(ctx);
      expect(ctx.res.writeHead).toHaveBeenCalledWith(expect.any(Number), expect.anything());
    }
    expect(signIn).not.toHaveBeenCalled();
  });

  it("limits concurrent attempts, cancels on disconnect and allows retry", async () => {
    const login = routes().getExact("POST /api/v1/models/chatgpt/login")!;
    const first = context({ type: "summarizer" });
    const signIn = vi.spyOn(auth, "runLogin").mockImplementationOnce((opts) =>
      new Promise((_, reject) => opts!.signal!.addEventListener("abort", () => reject(opts!.signal!.reason))),
    ).mockResolvedValue(grant);
    const pending = login(first);
    await vi.waitFor(() => expect(signIn).toHaveBeenCalledOnce());
    const second = context({ type: "skillEvolver" });
    await login(second);
    expect(second.res.writeHead).toHaveBeenCalledWith(409, expect.anything());
    first.res.emit("close");
    await pending;
    expect(await login(context({ type: "skillEvolver" }))).toMatchObject({ ok: true });
  });

  it("never forwards OAuth errors or paths to the viewer", async () => {
    vi.spyOn(auth, "runLogin").mockRejectedValue(new Error("private-path: synthetic-code"));
    const login = routes().getExact("POST /api/v1/models/chatgpt/login")!;
    expect(await login(context({ type: "summarizer" }))).toEqual({ ok: false, reason: "failed" });
  });

  it.each([["summarizer", "main-file"], ["skillEvolver", "skill-file"]])(
    "only probes server credentials for %s", async (type, file) => {
      const getToken = vi.spyOn(auth, "getAccessToken").mockResolvedValue({ accessToken: "synthetic", expiresAt: 1 });
      const probe = routes().getExact("POST /api/v1/models/test")!;
      for (const chatgpt of [undefined, { tokenFile: "request-file" }]) {
        const body = Buffer.from(JSON.stringify({ type, provider: "chatgpt", chatgpt }));
        expect(await probe({ body } as RouteContext)).toMatchObject({ ok: true });
        expect(getToken).toHaveBeenLastCalledWith({ file });
      }
    },
  );

  it("does not expose file errors from the sign-in check", async () => {
    vi.spyOn(auth, "getAccessToken").mockRejectedValue(new Error("EACCES: private-path"));
    const probe = routes().getExact("POST /api/v1/models/test")!;
    const result = await probe({ body: Buffer.from('{"provider":"chatgpt"}') } as RouteContext);
    expect(result).toMatchObject({ ok: false, error: expect.not.stringContaining("private-path") });
  });

  it.each(["llm", "skillEvolver", "l3Llm"])("blocks changing %s credential paths via HTTP", async (slot) => {
    const patch = routes().getExact("PATCH /api/v1/config")!;
    const body = Buffer.from(JSON.stringify({ [slot]: { chatgpt: { tokenFile: "request-file" } } }));
    const res = { writeHead: vi.fn(), end: vi.fn() };
    await patch({ body, res } as unknown as RouteContext);
    expect(res.writeHead).toHaveBeenCalledWith(400, expect.anything());
    expect(patchConfig).not.toHaveBeenCalled();
  });
});

describe("local embedding model probe", () => {
  it("tests unsaved local model source and offline settings", async () => {
    const create = vi.fn(() => ({ embedOne: vi.fn(async () => Float32Array.from([1, 0])) }));
    const local = { remoteHost: "https://mirror.example/", modelPath: "/models", offline: true };
    await expect(probeLocalEmbedding("test/model", create, local)).resolves.toBe(2);
    expect(create).toHaveBeenCalledWith("test/model", local);
  });
  it("loads the default MiniLM model and verifies a real vector", async () => {
    const embedOne = vi.fn(async () => Float32Array.from([0.1, 0.2, 0.3]));
    const create = vi.fn(() => ({ embedOne }));

    await expect(probeLocalEmbedding("", create)).resolves.toBe(3);
    expect(create).toHaveBeenCalledWith("Xenova/all-MiniLM-L6-v2");
    expect(embedOne).toHaveBeenCalledWith("ping");
  });

  it("surfaces download/load guidance on failure", async () => {
    const embedOne = vi.fn(async () => {
      throw new Error("fetch failed");
    });

    await expect(
      probeLocalEmbedding("custom/minilm", () => ({ embedOne })),
    ).rejects.toThrow(
      "Local embedding model download/load failed; check access to Hugging Face: fetch failed",
    );
  });
});
