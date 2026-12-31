import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const { npm_command, npm_config_global, CI } = process.env;
if (npm_command === 'install' && npm_config_global === 'true' && !CI) {
  // Keep the package installed if local setup fails so memos doctor is available.
  const run = (entry, ...args) => {
    const path = fileURLToPath(new URL(`../dist/runtime/${entry}.js`, import.meta.url));
    return spawnSync(process.execPath, [path, ...args], { stdio: 'inherit' }).status === 0;
  };
  if (!run('deploy', '--postinstall')) {
    console.warn('MemOS 已安装，自动部署未完成。请运行 memos doctor 检查本地服务。');
  } else if (!run('open')) {
    console.warn('MemOS 已部署，工作台未能打开。请运行 memos doctor 检查本地服务。');
  }
}
