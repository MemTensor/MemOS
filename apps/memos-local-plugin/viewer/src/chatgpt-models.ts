import { api, ApiError } from "./api/client";

export type ChatGptSlot = "summarizer" | "skillEvolver";
type Model = { slug: string; displayName?: string };
type ListResponse = { ok: true; models: Model[] } | { ok: false; reason: "sign_in" | "unavailable" };
export type ChatGptCatalog = {
  state: "checking" | "unknown" | "signed_out" | "local_only" | "loading" | "failed" | "ready";
  models: Model[];
};

export async function loadChatGptCatalog(
  type: ChatGptSlot,
  signal: AbortSignal,
  publish: (catalog: ChatGptCatalog) => void,
): Promise<void> {
  const update = (state: ChatGptCatalog["state"], models: Model[] = []) => {
    if (!signal.aborted) publish({ state, models });
  };

  // A failed catalog request can leave a valid session. Only show that
  // session as connected if the local credential check actually succeeded.
  let signedIn = false;
  update("checking");
  try {
    const status = await api.post<{ signedIn: boolean }>("/api/v1/models/chatgpt/status", { type }, { signal });
    if (signal.aborted) return;
    if (!status.signedIn) return update("signed_out");
    signedIn = true;
    update("loading");
    const result = await api.post<ListResponse>("/api/v1/models/chatgpt/list", { type }, { signal });
    if (result.ok) update("ready", result.models);
    else update(result.reason === "sign_in" ? "signed_out" : "failed");
  } catch (err) {
    if (err instanceof ApiError && err.code === "local_only") update("local_only");
    else update(signedIn ? "failed" : "unknown");
  }
}
