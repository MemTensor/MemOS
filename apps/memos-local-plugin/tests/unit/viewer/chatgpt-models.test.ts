import { afterEach, describe, expect, it, vi } from "vitest";

import { api } from "../../../viewer/src/api/client";
import { loadChatGptCatalog } from "../../../viewer/src/chatgpt-models";

describe("ChatGPT model picker", () => {
  afterEach(() => vi.restoreAllMocks());

  it("does not request models before sign-in or claim a failed status check succeeded", async () => {
    const post = vi.spyOn(api, "post").mockResolvedValueOnce({ signedIn: false }).mockRejectedValueOnce(new Error());
    const update = vi.fn();
    const ctrl = new AbortController();
    await loadChatGptCatalog("summarizer", ctrl.signal, update);
    expect(update).toHaveBeenLastCalledWith({ state: "signed_out", models: [] });
    await loadChatGptCatalog("summarizer", ctrl.signal, update);
    expect(update).toHaveBeenLastCalledWith({ state: "unknown", models: [] });
    expect(post.mock.calls.map(([path]) => path)).toEqual(Array(2).fill("/api/v1/models/chatgpt/status"));
  });

  it("only sends the slot and preserves server ordering and exact model IDs", async () => {
    const models = [{ slug: "Test-X", displayName: "Test X" }, { slug: "model-a" }];
    const post = vi.spyOn(api, "post").mockResolvedValueOnce({ signedIn: true }).mockResolvedValueOnce({ ok: true, models });
    const update = vi.fn();
    const { signal } = new AbortController();
    await loadChatGptCatalog("skillEvolver", signal, update);
    expect(post).toHaveBeenLastCalledWith("/api/v1/models/chatgpt/list", { type: "skillEvolver" }, { signal });
    expect(update).toHaveBeenLastCalledWith({ state: "ready", models });
  });

  it("discards a stale response after switching providers or signing in again", async () => {
    const ctrl = new AbortController();
    const update = vi.fn();
    vi.spyOn(api, "post").mockResolvedValueOnce({ signedIn: true }).mockImplementationOnce(async () => {
      ctrl.abort();
      return { ok: true, models: [{ slug: "stale" }] };
    });
    await loadChatGptCatalog("summarizer", ctrl.signal, update);
    expect(update).toHaveBeenLastCalledWith({ state: "loading", models: [] });
  });
});
