import { appendFile } from 'node:fs/promises';
import { join } from 'node:path';
import { defaultDataDir } from '../config/config.ts';

export async function warn(message: string) {
  const line = `[warning] ${message.replace(/[\r\n]+/g, ' ').trim()}\n`;
  const path = join(defaultDataDir(), 'service.log');
  try {
    await appendFile(path, `${new Date().toISOString()} [deploy] ${line}`, { mode: 0o600 });
  } catch { /* Deployment diagnostics are best-effort and stay off the terminal. */ }
}
