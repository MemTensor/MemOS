import { updateInstalledAdapters } from '../adapters/installer.ts';
import { codexAuthorization } from '../adapters/codex-cli/authorization.ts';

try {
  const results = await updateInstalledAdapters();
  if (!results.length) process.stdout.write('No Agents are configured; no integration update is needed.\n');
  for (const result of results) {
    if (result.status === 'failed') {
      process.stderr.write(`[failed] ${result.id}: ${result.error}\n`);
      process.exitCode = 1;
    } else {
      process.stdout.write(`[${result.status === 'updated' ? 'updated' : 'unchanged'}] ${result.id}\n`);
      for (const instruction of result.instructions ?? []) process.stdout.write(`  ${instruction}\n`);
      if (result.id === 'codex-cli') {
        const authorization = await codexAuthorization.check();
        process.stdout.write(authorization.status === 'active' ? '  MemOS integration is active: Hooks are enabled and trusted.\n'
          : `${authorization.status === 'pending' ? '  approval pending' : '  approval unverified'}: Review and trust MemOS in Codex Desktop Settings → Hooks or Review hooks; use /hooks in the CLI. Then recheck authorization in the Viewer.\n`);
      }
    }
  }
} catch (error) {
  process.stderr.write(`Integration deployment update failed: ${String(error)}\n`);
  process.exitCode = 1;
}
