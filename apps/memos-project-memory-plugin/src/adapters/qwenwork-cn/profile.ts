import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  id: 'qwenwork-cn', agentId: 'qwenwork-cn', name: '千问办公 (QwenWorkCN)', kind: 'hook',
  command: 'qwenwork', versions: ['2.3.4'], configPath: '.qwenworkcn/settings.json',
  skillPath: '.qwenworkcn/identities', retention: 'request-view',
  limitations: ['适用于 macOS 千问办公 2.3.4 的本地 OpenCode/Flash 执行链路；不回填安装前历史。首次安装需指定千问办公当前账号提供的个人 Skill 目标路径，目录无需预先存在；更新沿用安装记录。真实对话兼容性待验证。'],
};
