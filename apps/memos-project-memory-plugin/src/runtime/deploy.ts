import { appendFile } from 'node:fs/promises';
import { join } from 'node:path';
import { defaultDataDir } from '../config/config.ts';
import { manageService } from './manage.ts';
import { deployAdapters } from '../adapters/installer.ts';
import { codexAuthorization } from '../adapters/codex-cli/authorization.ts';

async function warn(message: string) {
  const line = `[warning] ${message.replace(/[\r\n]+/g, ' ').trim()}\n`;
  const path = join(defaultDataDir(), 'service.log');
  try {
    await appendFile(path, `${new Date().toISOString()} [deploy] ${line}`, { mode: 0o600 });
  } catch { /* Deployment diagnostics are best-effort and stay off the terminal. */ }
}

async function configureAgents() {
  const results = await deployAdapters();
  for (const result of results) {
    if (result.status === 'failed') {
      await warn(`${result.id}: ${result.error}`);
    }
    for (const instruction of result.instructions ?? []) {
      if (instruction.startsWith('MCP registration failed:')) await warn(`${result.id}: ${instruction}`);
    }
  }

  const codex = results.find(result => result.id === 'codex-cli');
  if (codex?.status === 'failed') {
    process.stderr.write('[failed] ChatGPT: See service.log for details.\n');
  } else if (codex?.status === 'updated' || codex?.status === 'unchanged') {
    const { status } = await codexAuthorization.check();
    const message = status === 'active' ? 'MemOS integration is active: Hooks are enabled and trusted.'
      : `${status === 'pending' ? 'approval pending' : 'approval unverified'}: Review and trust MemOS in ChatGPT under Settings → Hooks or Review hooks. In the codex command line, use /hooks. Then recheck authorization in the Viewer.`;
    process.stdout.write(`[${codex.status}] ChatGPT: ${message}\n`);
  }
}

try {
  await manageService('upgrade');
  await configureAgents().catch(error => warn(`Agent integration update failed: ${String(error)}`));
} catch (error) {
  process.stderr.write(`Local service upgrade failed: ${String(error)}\n`);
  process.exitCode = 1;
}
