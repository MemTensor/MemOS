/**
 * Sign in with ChatGPT credentials: refresh, rotation, cross-process lock,
 * recovery and host ID. Synthetic token files in a temp folder only.
 */

import { generateKeyPairSync, sign } from "node:crypto";
import { chmod, mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
import { createServer, get as httpGet } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { afterEach, describe, expect, it, vi } from "vitest";

import {
  ChatGptAuthError,
  CHATGPT_JWKS_URL,
  REQUIRED_PLAN_SCOPE,
  getAccessToken,
  getOrCreateHostId,
  hostIdFile,
  isValidHostId,
  listChatGptModels,
  restrictToOwner,
  runLogin,
  verifyIdToken,
} from "../../../core/llm/chatgpt-auth.js";

function jsonResponse(obj: unknown, status: number): Response {
  return new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });
}

const NOW = 5_000_000;
const dirs: string[] = [];

async function tokenFixture(overrides: Record<string, unknown> = {}) {
  const dir = await mkdtemp(join(tmpdir(), "memos-chatgpt-test-"));
  dirs.push(dir);
  const file = join(dir, "chatgpt-oauth.json");
  await writeFile(
    file,
    JSON.stringify({
      version: 1,
      issuer: "https://auth.openai.com",
      client_id: "oaiapp_test",
      subject: "test-subject",
      ext_agent_host_id: "urn:uuid:11111111-1111-4111-8111-111111111111",
      access_token: "synthetic-access-1",
      refresh_token: "synthetic-refresh-1",
      expires_at: NOW + 60_000, // inside the 5-minute refresh margin
      scopes: ["openid", "offline_access", "resource.invoke", "chatgpt.tokens.use.direct"],
      saved_at: "2026-01-01T00:00:00.000Z",
      ...overrides,
    }),
  );
  return { dir, file };
}

afterEach(async () => {
  await Promise.all(dirs.splice(0).map((d) => rm(d, { recursive: true, force: true })));
});

describe("chatgpt-auth getAccessToken", () => {
  it.each(["openid", ""])("persists rotation but refuses a reduced scope (%s) immediately", async (scope) => {
    const { file } = await tokenFixture();
    const fetchImpl = vi.fn(async () => jsonResponse({
      access_token: "rotated", refresh_token: "new-refresh", scope,
    }, 200));
    await expect(getAccessToken({ file, now: () => NOW, fetchImpl })).rejects.toMatchObject({ kind: "missing_scope" });
    expect(JSON.parse(await readFile(file, "utf8")).refresh_token).toBe("new-refresh");
    await expect(getAccessToken({ file, now: () => NOW, fetchImpl })).rejects.toMatchObject({ kind: "missing_scope" });
    expect(fetchImpl).toHaveBeenCalledTimes(1);
  });

  it("rejects malformed credentials before attempting refresh", async () => {
    const { file } = await tokenFixture({ access_token: {}, refresh_token: 1 });
    const fetchImpl = vi.fn();
    await expect(getAccessToken({ file, now: () => NOW, fetchImpl })).rejects.toMatchObject({ kind: "not_signed_in" });
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it("refreshes near expiry, rotates both tokens, and parallel callers refresh only once", async () => {
    const { file } = await tokenFixture();
    let refreshes = 0;
    const fetchImpl = (async (_url: string, init: RequestInit) => {
      refreshes++;
      const form = new URLSearchParams(String(init.body));
      expect(form.get("grant_type")).toBe("refresh_token");
      expect(form.get("client_id")).toBe("oaiapp_test");
      expect(form.get("resource")).toBe("https://api.openai.com/v1");
      expect(form.get("scope")).toBeNull();
      await new Promise((r) => setTimeout(r, 50));
      return jsonResponse(
        { access_token: "synthetic-access-2", refresh_token: "synthetic-refresh-2", expires_in: 3600 },
        200,
      );
    }) as unknown as typeof fetch;
    const [a, b] = await Promise.all([
      getAccessToken({ file, fetchImpl, now: () => NOW }),
      getAccessToken({ file, fetchImpl, now: () => NOW }),
    ]);
    expect(refreshes).toBe(1);
    expect(a.accessToken).toBe("synthetic-access-2");
    expect(b.accessToken).toBe("synthetic-access-2");
    const saved = JSON.parse(await readFile(file, "utf8"));
    expect(saved.refresh_token).toBe("synthetic-refresh-2");
    expect(saved.expires_at).toBe(NOW + 3_600_000);
  });

  it("returns a fresh token without any network call", async () => {
    const { file } = await tokenFixture({ expires_at: NOW + 3_000_000 });
    const fetchImpl = (async () => {
      throw new Error("no fetch expected");
    }) as unknown as typeof fetch;
    const t = await getAccessToken({ file, fetchImpl, now: () => NOW });
    expect(t.accessToken).toBe("synthetic-access-1");
  });

  it("clears tokens and asks for sign-in on invalid_grant", async () => {
    const { file } = await tokenFixture();
    await expect(
      getAccessToken({
        file,
        now: () => NOW,
        fetchImpl: (async () => jsonResponse({ error: "invalid_grant" }, 400)) as unknown as typeof fetch,
      }),
    ).rejects.toSatisfy((e: unknown) => e instanceof ChatGptAuthError && e.kind === "reauth_required");
    const saved = JSON.parse(await readFile(file, "utf8"));
    expect(saved.reauth_required).toBe(true);
    expect(saved.refresh_token).toBe("");
    expect(saved.client_id).toBe("oaiapp_test"); // kept for re-sign-in
  });

  it("leaves the token file untouched on a transient refresh error", async () => {
    const { file } = await tokenFixture();
    const before = await readFile(file, "utf8");
    await expect(
      getAccessToken({
        file,
        now: () => NOW,
        fetchImpl: (async () => jsonResponse({}, 502)) as unknown as typeof fetch,
      }),
    ).rejects.toSatisfy((e: unknown) => e instanceof ChatGptAuthError && e.kind === "transient");
    expect(await readFile(file, "utf8")).toBe(before);
  });

  it("reports not_signed_in when the token file is missing", async () => {
    await expect(
      getAccessToken({ file: join(tmpdir(), "memos-chatgpt-missing-token-file.json") }),
    ).rejects.toSatisfy((e: unknown) => e instanceof ChatGptAuthError && e.kind === "not_signed_in");
  });

  it("treats a corrupt or incomplete token file as not signed in", async () => {
    const { file } = await tokenFixture();
    await writeFile(file, "{ not json");
    await expect(getAccessToken({ file, now: () => NOW })).rejects.toSatisfy(
      (e: unknown) => e instanceof ChatGptAuthError && e.kind === "not_signed_in",
    );
    await writeFile(file, JSON.stringify({ client_id: "oaiapp_test", expires_at: NOW }));
    await expect(getAccessToken({ file, now: () => NOW })).rejects.toSatisfy(
      (e: unknown) => e instanceof ChatGptAuthError && e.kind === "not_signed_in",
    );
  });

  it("releases its own lock, but never a lock a peer re-created meanwhile", async () => {
    const { file } = await tokenFixture();
    const ok = (async () =>
      jsonResponse({ access_token: "synthetic-access-2", refresh_token: "synthetic-refresh-2", expires_in: 3600 }, 200)
    ) as unknown as typeof fetch;
    await getAccessToken({ file, fetchImpl: ok, now: () => NOW });
    await expect(stat(`${file}.lock`)).rejects.toMatchObject({ code: "ENOENT" });

    const second = await tokenFixture();
    const peer = (async () => {
      // A peer treated our lock as stale and took it over.
      await writeFile(`${second.file}.lock`, "peer-owner");
      return jsonResponse({ access_token: "a", refresh_token: "r", expires_in: 3600 }, 200);
    }) as unknown as typeof fetch;
    await getAccessToken({ file: second.file, fetchImpl: peer, now: () => NOW });
    expect(await readFile(`${second.file}.lock`, "utf8")).toBe("peer-owner");
  });

  it("rejects a grant without the plan scope", async () => {
    const { file } = await tokenFixture({ scopes: ["openid", "offline_access"], expires_at: NOW + 3_000_000 });
    await expect(getAccessToken({ file, now: () => NOW })).rejects.toSatisfy(
      (e: unknown) => e instanceof ChatGptAuthError && e.kind === "missing_scope",
    );
  });
});

describe("chatgpt-auth host ID", () => {
  it("creates a urn:uuid v4 once, persists it, reuses it, and replaces an invalid legacy value", async () => {
    const dir = await mkdtemp(join(tmpdir(), "memos-chatgpt-hostid-"));
    dirs.push(dir);
    const file = join(dir, "chatgpt-oauth.json");
    const a = await getOrCreateHostId(file);
    expect(a).toMatch(/^urn:uuid:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    expect((await readFile(hostIdFile(file), "utf8")).trim()).toBe(a);
    expect(await getOrCreateHostId(file)).toBe(a);
    expect(await getOrCreateHostId(file, "memos-local-old-format")).toBe(a);
    const given = "urn:uuid:22222222-2222-4222-8222-222222222222";
    expect(await getOrCreateHostId(file, given)).toBe(given);
  });

  it("accepts only the documented opaque formats", () => {
    expect(isValidHostId("did:key:z6Mk")).toBe(true);
    expect(isValidHostId("urn:ietf:params:oauth:jwk-thumbprint:sha-256:abc")).toBe(true);
    expect(isValidHostId("someone@example.com")).toBe(false);
    expect(isValidHostId(undefined)).toBe(false);
  });
});

describe("chatgpt-auth permissions", () => {
  it.skipIf(process.platform === "win32")("preserves an existing credential parent when creating the host ID", async () => {
    const { dir, file } = await tokenFixture();
    await chmod(dir, 0o755);
    await getOrCreateHostId(file);
    expect((await stat(dir)).mode & 0o777).toBe(0o755);
    expect((await stat(hostIdFile(file))).mode & 0o777).toBe(0o600);
  });

  it("restrictToOwner keeps a folder usable by its owner (directories stay traversable)", async () => {
    const dir = await mkdtemp(join(tmpdir(), "memos-chatgpt-perm-"));
    dirs.push(dir);
    expect(typeof (await restrictToOwner(dir))).toBe("boolean");
    await writeFile(join(dir, "inside.txt"), "ok");
    expect(await readFile(join(dir, "inside.txt"), "utf8")).toBe("ok");
  });
});

describe("chatgpt-auth model list", () => {
  it("keeps rows without a visibility field and drops hidden ones", async () => {
    const fetchImpl = (async () =>
      jsonResponse(
        {
          data: [
            { id: "plain-model" },
            { slug: "listed", visibility: "list", display_name: "Listed" },
            { slug: "hidden", visibility: "hide" },
          ],
        },
        200,
      )) as unknown as typeof fetch;
    const models = await listChatGptModels("synthetic-access", fetchImpl);
    expect(models.map((m) => m.slug)).toEqual(["plain-model", "listed"]);
  });
});

describe("chatgpt-auth id_token verification", () => {
  const b64 = (o: unknown) => Buffer.from(JSON.stringify(o)).toString("base64url");
  const token = (kid?: string) => `${b64({ alg: "RS256", ...(kid ? { kid } : {}) })}.${b64({ sub: "s" })}.c2ln`;

  it("fails clearly when the JWKS endpoint errors", async () => {
    const fetchImpl = (async () => new Response("oops", { status: 500 })) as unknown as typeof fetch;
    await expect(verifyIdToken(token("k1"), "client", "nonce", fetchImpl)).rejects.toThrow(
      "id_token JWKS fetch failed: HTTP 500",
    );
  });

  it("does not fall back to a lone key whose kid differs from the token's", async () => {
    const fetchImpl = (async () =>
      jsonResponse({ keys: [{ kty: "RSA", kid: "other", n: "AQAB", e: "AQAB" }] }, 200)) as unknown as typeof fetch;
    await expect(verifyIdToken(token("k1"), "client", "nonce", fetchImpl)).rejects.toThrow(
      "id_token signing key not found in JWKS",
    );
  });
});

describe("chatgpt-auth runLogin", () => {
  const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });

  function mockExchange(nonce: string, sub: string | null, scope?: string): void {
    const encode = (data: object) => Buffer.from(JSON.stringify(data)).toString("base64url");
    const payload = encode({ iss: "https://auth.openai.com", aud: "oaiapp_test", nonce, sub, exp: Date.now() / 1000 + 600 });
    const unsigned = encode({ alg: "RS256", kid: "test" }) + "." + payload;
    const signature = sign("RSA-SHA256", Buffer.from(unsigned), privateKey).toString("base64url");
    vi.stubGlobal("fetch", vi.fn(async (url) => url === CHATGPT_JWKS_URL
      ? jsonResponse({ keys: [{ ...publicKey.export({ format: "jwk" }), kid: "test" }] }, 200)
      : jsonResponse({
          access_token: "synthetic-access", refresh_token: "synthetic-refresh", expires_in: 3600,
          id_token: sub === null ? undefined : unsigned + "." + signature, scope,
        }, 200)));
  }

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  /** GET a loopback URL with node:http (independent of a stubbed global fetch). */
  function hit(url: URL): Promise<number> {
    return new Promise((resolve, reject) => {
      httpGet(url, (res) => {
        res.resume();
        resolve(res.statusCode ?? 0);
      }).on("error", reject);
    });
  }

  /** Callback URL for the authorize URL handed to the browser. */
  function callbackFor(authorizeUrl: string, extra: Record<string, string>): URL {
    const u = new URL(authorizeUrl);
    const redirect = new URL(u.searchParams.get("redirect_uri")!);
    redirect.searchParams.set("state", u.searchParams.get("state")!);
    for (const [k, v] of Object.entries(extra)) redirect.searchParams.set(k, v);
    return redirect;
  }

  it("never prints the ID token, and ignores stray callbacks without this sign-in's state", async () => {
    const { file } = await tokenFixture({ id_token: "synthetic.id.token" });
    const printed: string[] = [];
    let browserUrl = "";
    let strayStatus = 0;
    const login = runLogin({
      file,
      port: 0,
      print: (l) => printed.push(l),
      openBrowser: (url) => {
        browserUrl = url;
        void (async () => {
          const stray = callbackFor(url, { error: "access_denied" });
          stray.searchParams.set("state", "not-this-sign-in");
          strayStatus = await hit(stray);
          await hit(callbackFor(url, { error: "access_denied" }));
        })();
      },
      timeoutMs: 10_000,
    });
    await expect(login).rejects.toThrow("sign-in failed: access_denied");
    expect(strayStatus).toBe(400);
    expect(new URL(browserUrl).searchParams.has("id_token_hint")).toBe(false);
    expect(printed.join("\n")).not.toContain("synthetic.id.token");
    expect(printed.join("\n")).not.toContain("id_token_hint");
  });

  it.each([null, "", "other-account"])("does not overwrite an account without a verified matching subject (%s)", async (sub) => {
    const { file } = await tokenFixture();
    const original = await readFile(file, "utf8");
    const login = runLogin({
      file, port: 0, print: () => {},
      openBrowser(url) {
        mockExchange(new URL(url).searchParams.get("nonce")!, sub, REQUIRED_PLAN_SCOPE);
        void hit(callbackFor(url, { code: "synthetic-code" }));
      },
    });
    await expect(login).rejects.toThrow(/id_token|different ChatGPT account/);
    expect(await readFile(file, "utf8")).toBe(original);
  });

  it("cancels a viewer sign-in and releases its loopback listener", async () => {
    const { file } = await tokenFixture();
    const controller = new AbortController();
    let callback: URL;
    const login = runLogin({
      file, port: 0, print: () => {}, signal: controller.signal, timeoutMs: 300,
      openBrowser(url) {
        callback = callbackFor(url, { code: "unused" });
        controller.abort();
      },
    });
    await expect(login).rejects.toMatchObject({ name: "AbortError" });
    await expect(hit(callback!)).rejects.toMatchObject({ code: "ECONNREFUSED" });
  });

  it("keeps the previous credentials if a viewer grant lacks plan access", async () => {
    const { file } = await tokenFixture();
    const original = await readFile(file, "utf8");
    await expect(runLogin({
      file, port: 0, print: () => {}, requirePlanScope: true,
      openBrowser(url) {
        mockExchange(new URL(url).searchParams.get("nonce")!, "test-subject");
        void hit(callbackFor(url, { code: "synthetic-code" }));
      },
    })).rejects.toMatchObject({ kind: "missing_scope" });
    expect(await readFile(file, "utf8")).toBe(original);
  });

  it("does not infer plan permission from the requested or callback scopes", async () => {
    const { file } = await tokenFixture();
    const login = await runLogin({
      file, port: 0, print: () => {},
      openBrowser(url) {
        mockExchange(new URL(url).searchParams.get("nonce")!, "test-subject");
        void hit(callbackFor(url, { code: "synthetic-code", scope: REQUIRED_PLAN_SCOPE }));
      },
    });
    expect(login.scopes).not.toContain(REQUIRED_PLAN_SCOPE);
    await expect(getAccessToken({ file })).rejects.toMatchObject({ kind: "missing_scope" });
  });

  it("validates a signed registration, keeps the parent permissions and reports a busy port", async () => {
    const dir = await mkdtemp(join(tmpdir(), "memos-chatgpt-login-"));
    dirs.push(dir);
    const file = join(dir, "chatgpt-oauth.json");
    const blocker = createServer();
    await new Promise<void>((r) => blocker.listen(0, "127.0.0.1", () => r()));
    const busyPort = (blocker.address() as AddressInfo).port;
    if (process.platform !== "win32") await chmod(dir, 0o755);
    const printed: string[] = [];
    try {
      const res = await runLogin({
        file,
        port: busyPort,
        print: (l) => printed.push(l),
        openBrowser: (url) => {
          mockExchange(new URL(url).searchParams.get("nonce")!, "test-subject", REQUIRED_PLAN_SCOPE);
          void hit(callbackFor(url, { code: "synthetic-code", client_id: "oaiapp_test" }));
        },
        timeoutMs: 10_000,
      });
      expect(res.scopes).toContain("chatgpt.tokens.use.direct");
      expect(printed.some((l) => l.includes(`Port ${busyPort} is busy`))).toBe(true);
      const saved = JSON.parse(await readFile(file, "utf8"));
      expect(saved.subject).toBe("test-subject");
      if (process.platform !== "win32") {
        expect((await stat(dir)).mode & 0o777).toBe(0o755);
        expect((await stat(file)).mode & 0o777).toBe(0o600);
      }
      expect(saved.scopes).toContain("chatgpt.tokens.use.direct");
    } finally {
      blocker.close();
    }
  });
});
