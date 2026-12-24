import { afterEach, expect, it, vi } from "vitest";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetModules();
});

it("consumes the workspace fragment, revalidates the visible page and never sends its capability to other origins", async () => {
  const token = "a".repeat(43);
  const storage = new Map<string, string>();
  const replaceState = vi.fn();
  vi.stubGlobal("location", { pathname: "/", search: "?workspace=1", hash: "#" + token });
  vi.stubGlobal("history", { replaceState });
  vi.stubGlobal("sessionStorage", {
    getItem: storage.get.bind(storage),
    setItem: storage.set.bind(storage),
  });
  const fetch = vi
    .fn()
    .mockResolvedValueOnce(new Response('{"total":2}', { headers: { etag: '"v1"' } }))
    .mockResolvedValueOnce(new Response(null, { status: 304 }))
    .mockResolvedValueOnce(new Response('{"total":1}'));
  vi.stubGlobal("fetch", fetch);
  const { api } = await import("../../../viewer/src/api/client");
  const { canView } = await import("../../../viewer/src/stores/workspace");
  expect(replaceState).toHaveBeenCalledWith(null, "", "/?workspace=1#/overview");
  expect(canView("/settings")).toBe(false);
  expect(canView("/admin")).toBe(false);
  expect(canView("/analytics")).toBe(true);
  const path = "/api/v1/traces?client=claude";
  expect(await api.get(path)).toEqual({ total: 2 });
  expect(new Headers(fetch.mock.calls[0][1].headers).get("authorization")).toBe("Bearer " + token);
  expect(await api.get(path)).toEqual({ total: 2 });
  expect(new Headers(fetch.mock.calls[1][1].headers).get("if-none-match")).toBe('"v1"');
  expect(await api.get("/api/v1/traces?client=codex")).toEqual({ total: 1 });
  expect(new Headers(fetch.mock.calls[2][1].headers).has("if-none-match")).toBe(false);
  await expect(api.get("https://example.org/api/v1/health")).rejects.toThrow();
  await expect(api.post("/api/v1/traces/delete")).rejects.toThrow();
  await expect(api.blob("/api/v1/export")).rejects.toThrow();
  await expect(api.postRaw("/api/v1/import", new Blob())).rejects.toThrow();
  expect(fetch).toHaveBeenCalledTimes(3);
  location.hash = "#/memories";
  vi.resetModules();
  expect((await import("../../../viewer/src/stores/workspace")).workspaceToken).toBe(token);
});
