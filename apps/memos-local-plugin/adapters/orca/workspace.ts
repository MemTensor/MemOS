import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { realpathSync } from "node:fs";
import { homedir } from "node:os";
import { isAbsolute } from "node:path";

export const orca = "/Applications/Orca.app/Contents/Resources/bin/orca";

interface LocationResponse {
  ok: boolean;
  result?: {
    places?: { orcaSessionId: string; kind: string; hostId: string; worktreeId: string }[];
  };
}

function showSession(profile: string, id: string): LocationResponse {
  // Do not inherit CLI handoff, remote pairing or shell startup overrides from a project.
  const output = execFileSync(
    orca,
    ["agent", "show", "orca_session_id:" + id, "--environment", "local", "--json"],
    {
      env: { PATH: "/usr/bin:/bin:/usr/sbin:/sbin", HOME: homedir(), ORCA_USER_DATA_PATH: profile },
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
      timeout: 1600,
      maxBuffer: 256 * 1024,
    },
  );
  return JSON.parse(output);
}

// A busy desktop can outlive the first CLI request. Retry only this read:
// replaying a hook could search twice or pair a reply with a different prompt.
function locateChat(profile: string, id: string, lookup: typeof showSession) {
  try {
    return lookup(profile, id);
  } catch (error) {
    if ((error as NodeJS.ErrnoException)?.code !== "ETIMEDOUT") throw error;
    return lookup(profile, id);
  }
}

function chatWorktree(env: NodeJS.ProcessEnv, lookup: typeof showSession) {
  const id = env.ORCA_AGENT_SESSION_ID;
  const profile = env.ORCA_USER_DATA_PATH;
  if (
    !id ||
    !profile ||
    !isAbsolute(profile) ||
    env.ORCA_CLI_COMMAND !== orca ||
    env.ORCA_REMOTE_PAIRING ||
    (env.ORCA_ENVIRONMENT && env.ORCA_ENVIRONMENT !== "local")
  )
    return;
  try {
    const response = locateChat(profile, id, lookup);
    const places = response.result?.places;
    if (response.ok !== true || !Array.isArray(places) || places.length !== 1) return;
    const place = places[0];
    if (
      place.orcaSessionId === id &&
      place.kind === "chat" &&
      place.hostId === "local" &&
      typeof place.worktreeId === "string"
    )
      return place.worktreeId;
    return;
  } catch {
    // A closed tab or an unavailable desktop must not block the agent.
    return;
  }
}

export function workspaceFor(env: NodeJS.ProcessEnv, cwd: string, lookup = showSession) {
  // Native Chat strips terminal identifiers. Resolve the session in its own desktop profile.
  const worktree =
    env.ORCA_STRUCTURED_SESSION === "1"
      ? chatWorktree(env, lookup)
      : env.ORCA_PANE_KEY && env.ORCA_WORKTREE_ID;
  if (!worktree) return;
  return keyFor(worktree, cwd);
}

export function keyFor(worktree: string, cwd: string) {
  return createHash("sha256")
    .update(worktree + "\0" + realpathSync(cwd))
    .digest("hex")
    .slice(0, 24);
}

export function worktreeKey(info: { id: string; path: string; hostId: string }, cwd: string) {
  if (info?.hostId !== "local" || !info.id || realpathSync(info.path) !== realpathSync(cwd))
    throw new Error("Expected the exact local Orca worktree root");
  return keyFor(info.id, cwd);
}
