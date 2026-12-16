import { appendFile } from 'node:fs/promises';
import { join } from 'node:path';
import { defaultDataDir } from '../config/config.ts';
import { manageService } from './manage.ts';
import { deployAdapters } from '../adapters/installer.ts';
import { codexAuthorization } from '../adapters/codex-cli/authorization.ts';

async function warn(message: string) {
  const line = `[warning] ${message.replace(/[\r\n]+/g, ' ').trim()}\n`;
  process.stderr.write(line);
  const path = join(defaultDataDir(), 'service.log');
  try {
    await appendFile(path, `${new Date().toISOString()} [deploy] ${line}`, { mode: 0o600 });
  } catch (error) {
    process.stderr.write(`[warning] Could not append to ${path}: ${String(error)}\n`);
  }
}

async function configureAgents() {
  const results = await deployAdapters();
  for (const result of results) {
    if (result.status === 'failed') {
      await warn(`${result.id}: ${result.error}`);
    } else {
      process.stdout.write(`[${result.status}] ${result.id}\n`);
      for (const instruction of result.instructions ?? []) {
        if (instruction.startsWith('MCP registration failed:')) await warn(`${result.id}: ${instruction}`);
        else process.stdout.write(`  ${instruction}\n`);
      }
      if (result.id === 'codex-cli' && ['updated', 'unchanged'].includes(result.status)) {
        const authorization = await codexAuthorization.check();
        process.stdout.write(authorization.status === 'active' ? '  MemOS integration is active: Hooks are enabled and trusted.\n'
          : `${authorization.status === 'pending' ? '  approval pending' : '  approval unverified'}: Review and trust MemOS in Codex Desktop Settings → Hooks or Review hooks; use /hooks in the CLI. Then recheck authorization in the Viewer.\n`);
      }
    }
  }
}

try {
  const service = await manageService('upgrade');
  process.stdout.write(`Local service ready: ${service.url} (${service.revision})\n`);
  await configureAgents().catch(error => warn(`Agent integration update failed: ${String(error)}`));
} catch (error) {
  process.stderr.write(`Local service upgrade failed: ${String(error)}\n`);
  process.exitCode = 1;
}
