import { setTimeout as delay } from "node:timers/promises";
import { createConnection, type Socket } from "node:net";
import type { Host } from "./memory.js";

export const quote = (s: string) => "'" + s.replaceAll("'", "'\\''") + "'";

export function hookConfig(host: Host, script: string, home = process.env.MEMOS_ORCA_HOME) {
  // Native Chat starts outside the shell that launched the memory service.
  const prefix = home ? "MEMOS_ORCA_HOME=" + quote(home) + " " : "";
  const command = prefix + [quote(process.execPath), quote(script), "hook", host].join(" ");
  const group = [{ hooks: [{ type: "command", command, timeout: 6 }] }];
  return { hooks: { UserPromptSubmit: group, Stop: group } };
}

// An async iterator may destroy a half-open Socket at EOF before the
// service has written the response. Keep the write side open until end().
export function readBounded(stream: NodeJS.ReadableStream): Promise<string> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    let size = 0;
    stream.on("data", (chunk: Buffer) => {
      size += chunk.length;
      if (size > 512 * 1024) {
        reject(new Error("Orca hook input too large"));
        return;
      }
      chunks.push(chunk);
    });
    stream.once("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    stream.once("error", reject);
    stream.once("close", () => reject(new Error("Orca hook closed")));
  });
}

export async function connectService(path: string, start?: () => void): Promise<Socket> {
  const deadline = Date.now() + 6200;
  let nextLaunch = 0;
  for (;;) {
    try {
      return await new Promise<Socket>((resolve, reject) => {
        const socket = createConnection(path);
        socket.once("error", reject);
        socket.once("connect", () => resolve(socket));
      });
    } catch (err) {
      if (
        !start ||
        Date.now() >= deadline ||
        !["ENOENT", "ECONNREFUSED"].includes((err as NodeJS.ErrnoException).code ?? "")
      )
        throw err;
      // Retry a failed cold start. The worker lease serializes concurrent attempts.
      if (Date.now() >= nextLaunch) {
        start();
        nextLaunch = Date.now() + 2000;
      }
      await delay(60);
    }
  }
}

export async function forward(path: string, host: Host, start?: () => void) {
  const input = JSON.parse(await readBounded(process.stdin));
  // Never forward tool payloads, environment or transcript paths.
  const { hook_event_name, session_id, prompt_id, turn_id, prompt, last_assistant_message } = input;
  const client = await connectService(path, start);
  client.setTimeout(5000, () => client.destroy());
  client.end(
    JSON.stringify({
      host,
      hook_event_name,
      session_id,
      prompt_id,
      turn_id,
      prompt,
      last_assistant_message,
    }),
  );
  const result = await readBounded(client);
  if (result && hook_event_name === "UserPromptSubmit") process.stdout.write(result + "\n");
}
