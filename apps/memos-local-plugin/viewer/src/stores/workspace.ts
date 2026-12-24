// Consume the capability before the hash router runs. Session storage allows
// reloads in the same tab without exposing the token in history or links.
export const readOnly =
  typeof location !== "undefined" && new URLSearchParams(location.search).get("workspace") === "1";

function readToken() {
  if (!readOnly) return "";
  const key = "memos.workspaceToken";
  if (/^#[-_a-zA-Z0-9]{43}$/.test(location.hash)) {
    const token = location.hash.slice(1);
    history.replaceState(null, "", location.pathname + location.search + "#/overview");
    sessionStorage.setItem(key, token);
    return token;
  }
  return sessionStorage.getItem(key) ?? "";
}

export const workspaceToken = readToken();

export function canView(path: string) {
  return !readOnly || ["/overview", "/memories", "/analytics", "/logs"].includes(path);
}
