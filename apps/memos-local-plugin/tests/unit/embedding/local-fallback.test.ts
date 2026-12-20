import { EventEmitter } from "node:events";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ProviderCallCtx } from "../../../core/embedding/types.js";

const { fork, pipeline, osPlatform, transformersEnv } = vi.hoisted(() => ({
  fork: vi.fn(),
  pipeline: vi.fn(),
  osPlatform: vi.fn(() => "linux"),
  transformersEnv: {
    remoteHost: undefined as string | undefined,
    localModelPath: "",
    cacheDir: "",
    allowRemoteModels: false,
  },
}));
vi.mock("node:child_process", () => ({ fork }));
vi.mock("node:os", async (original) => ({
  ...(await original<typeof import("node:os")>()),
  platform: osPlatform,
}));
vi.mock("@huggingface/transformers", () => ({
  pipeline,
  env: transformersEnv,
}));
import {
  LocalEmbeddingProvider,
  __resetLocalExtractorForTests,
} from "../../../core/embedding/providers/local.js";

class FakeChild extends EventEmitter {
  connected = true;
  channel = { ref: vi.fn(), unref: vi.fn() };
  ref = vi.fn();
  unref = vi.fn();
  send = vi.fn(
    (_message: unknown, callback?: (error: Error | null) => void) => {
      callback?.(null);
      return true;
    },
  );
  kill = vi.fn(() => {
    this.connected = false;
    this.emit("exit", 0, null);
    return true;
  });
}
let children: FakeChild[];
let providers: LocalEmbeddingProvider[];
function provider() {
  const p = new LocalEmbeddingProvider();
  providers.push(p);
  return p;
}
function ctx(signal?: AbortSignal): ProviderCallCtx {
  return {
    config: {
      provider: "local",
      model: "synthetic/model",
      dimensions: 2,
      local: { offline: true },
      openRouter: false,
      cache: { enabled: false, maxItems: 0 },
    },
    signal,
    log: {
      trace: vi.fn(),
      debug: vi.fn(),
      info: vi.fn(),
      warn: vi.fn(),
      error: vi.fn(),
    },
  };
}

function unsupportedDeviceError(): Error {
  return new Error('Unsupported device: "cpu". Should be one of: .');
}

beforeEach(() => {
  children = [];
  providers = [];
  pipeline.mockReset();
  fork.mockReset();
  fork.mockImplementation(() => {
    const child = new FakeChild();
    children.push(child);
    return child;
  });
  __resetLocalExtractorForTests();
});
afterEach(async () => {
  await Promise.all(providers.map((p) => p.close()));
  __resetLocalExtractorForTests();
});

describe("non-Windows local embedding process fallback", () => {
  it("retries in the isolated process when in-process Transformers has no supported devices", async () => {
    pipeline.mockRejectedValueOnce(unsupportedDeviceError());
    const p = provider();
    const pending = p.embed(["hello"], "query", ctx());
    await vi.waitFor(() => expect(fork).toHaveBeenCalledTimes(1));
    const child = children[0]!;
    expect(pipeline).toHaveBeenCalledTimes(1);
    await vi.waitFor(() => expect(child.send).toHaveBeenCalledTimes(1));
    const request = child.send.mock.calls[0]![0] as { id: number };
    child.emit("message", {
      type: "result",
      id: request.id,
      vectors: [[1, 0]],
    });
    await expect(pending).resolves.toEqual([[1, 0]]);
  });

  it("keeps using the isolated process for later requests", async () => {
    pipeline.mockRejectedValueOnce(unsupportedDeviceError());
    const p = provider();
    const first = p.embed(["a"], "query", ctx());
    await vi.waitFor(() => expect(fork).toHaveBeenCalledTimes(1));
    const child = children[0]!;
    await vi.waitFor(() => expect(child.send).toHaveBeenCalledTimes(1));
    const firstRequest = child.send.mock.calls[0]![0] as { id: number };
    child.emit("message", {
      type: "result",
      id: firstRequest.id,
      vectors: [[1, 0]],
    });
    await expect(first).resolves.toEqual([[1, 0]]);

    const second = p.embed(["b"], "query", ctx());
    await vi.waitFor(() => expect(child.send).toHaveBeenCalledTimes(2));
    const secondRequest = child.send.mock.calls[1]![0] as { id: number };
    child.emit("message", {
      type: "result",
      id: secondRequest.id,
      vectors: [[0, 1]],
    });
    await expect(second).resolves.toEqual([[0, 1]]);
    expect(pipeline).toHaveBeenCalledTimes(1);
  });

  it("drops a cached in-process extractor that fails at inference time", async () => {
    pipeline.mockResolvedValueOnce(async () => {
      throw unsupportedDeviceError();
    });
    const p = provider();
    const pending = p.embed(["hello"], "query", ctx());
    await vi.waitFor(() => expect(fork).toHaveBeenCalledTimes(1));
    const child = children[0]!;
    await vi.waitFor(() => expect(child.send).toHaveBeenCalledTimes(1));
    const request = child.send.mock.calls[0]![0] as { id: number };
    child.emit("message", {
      type: "result",
      id: request.id,
      vectors: [[1, 0]],
    });
    await expect(pending).resolves.toEqual([[1, 0]]);

    // The broken in-process extractor must not stay cached for other providers.
    pipeline.mockResolvedValueOnce(async () => ({
      data: new Float32Array([1, 2]),
    }));
    await expect(provider().embed(["x"], "query", ctx())).resolves.toEqual([
      [1, 2],
    ]);
    expect(pipeline).toHaveBeenCalledTimes(2);
  });

  it("does not fall back for unsupported-device errors with a non-empty device list", async () => {
    pipeline.mockRejectedValueOnce(
      new Error('Unsupported device: "cpu". Should be one of: wasm, webgpu.'),
    );
    await expect(provider().embed(["hello"], "query", ctx())).rejects.toThrow(
      "Unsupported device",
    );
    expect(fork).not.toHaveBeenCalled();
  });

  it("does not fall back for unrelated in-process errors", async () => {
    pipeline.mockRejectedValueOnce(new Error("model download failed"));
    await expect(
      provider().embed(["hello"], "query", ctx()),
    ).rejects.toThrow("model download failed");
    expect(fork).not.toHaveBeenCalled();
  });
});
