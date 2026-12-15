import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

const repoRoot = path.resolve(__dirname, "../../..");

describe("production dependency staging", () => {
  it("pins packaged tsx to the version tested with the approved esbuild scripts", () => {
    // DSH resolves the tarball's production dependencies without our dev lockfile.
    const pkg = JSON.parse(readFileSync(path.join(repoRoot, "package.json"), "utf8"));
    const lock = JSON.parse(readFileSync(path.join(repoRoot, "package-lock.json"), "utf8"));
    expect(pkg.dependencies.tsx).toBe(lock.packages["node_modules/tsx"].version);
    expect(pkg.allowScripts[`esbuild@${lock.packages["node_modules/esbuild"].version}`]).toBe(true);
  });

  it("ignores development-only peer conflicts in the Unix installer", () => {
    const source = readFileSync(path.join(repoRoot, "install.sh"), "utf8");
    const installCommand = source
      .split("\n")
      .find((line) => line.includes("npm install --omit=dev"));

    expect(installCommand).toBeDefined();
    expect(installCommand).toContain("--legacy-peer-deps");
  });

  it("ignores development-only peer conflicts in the Windows installer", () => {
    const source = readFileSync(path.join(repoRoot, "install.ps1"), "utf8");
    const installArguments = source
      .split("\n")
      .find((line) => line.includes('"install", "--omit=dev"'));

    expect(installArguments).toBeDefined();
    expect(installArguments).toContain('"--legacy-peer-deps"');
  });
});
