import { updateInstalledAdapters } from '../adapters/installer.ts';
import { codexAuthorization } from '../adapters/codex-cli/authorization.ts';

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
      if (result.id === 'codex-cli') {
        const authorization = await codexAuthorization.check();
        process.stdout.write(authorization.status === 'active' ? '  MemOS 接入已生效：Hook 已启用并受信任。\n'
          : `${authorization.status === 'pending' ? '  待授权' : '  授权待核验'}：请在 Codex Desktop 的 Settings → Hooks 或 Review hooks 中审核并信任 MemOS；CLI 使用 /hooks，完成后在 Viewer 重新检查授权。\n`);
      }
    }
  }
} catch (error) {
  process.stderr.write(`部署接入更新失败：${String(error)}\n`);
  process.exitCode = 1;
}
