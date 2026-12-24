import { batchProgress } from './batchProgress.ts';

export const brownDust2 = {
  id: 'browndust2',
  name: '棕色尘埃 2',
  icon: new URL('./browndust2.png', import.meta.url).href,
  progress: batchProgress,
  tasks: new Map<string, { title?: string; description: string }>([
    ['daily_free_draw', { title: '每日免费抽卡', description: '领取游戏内当天的免费抽卡机会。' }],
    ['start_game', { title: '开始游戏', description: '竖屏进入游戏，返回大厅并确认大厅可见。' }],
    ['mail_reward', { description: '从主页右上角打开邮箱，点击右下角的「全部领取」。' }],
  ]),
};
