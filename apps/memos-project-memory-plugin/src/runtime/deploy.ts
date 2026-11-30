import { updateInstalledAdapters } from '../adapters/installer.ts';

try {
  const results = await updateInstalledAdapters();
  if (!results.length) process.stdout.write('没有已配置的 Agent，无需更新接入。\n');
  for (const result of results) {
    if (result.status === 'failed') {
      process.stderr.write(`[失败] ${result.id}: ${result.error}\n`);
      process.exitCode = 1;
    } else {
      process.stdout.write(`[${result.status === 'updated' ? '已更新' : '无需更新'}] ${result.id}\n`);
      for (const instruction of result.instructions ?? []) process.stdout.write(`  ${instruction}\n`);
    }
  }
} catch (error) {
  process.stderr.write(`部署接入更新失败：${String(error)}\n`);
  process.exitCode = 1;
}
