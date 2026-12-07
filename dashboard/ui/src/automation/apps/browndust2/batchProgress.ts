import type { Progress, ProgressRow } from '../../progress';
import type { Run } from '../../types';

const stages = [
  { id: 'game', title: '确认游戏前台', hint: '识别当前游戏画面' },
  { id: 'gacha', title: '定位抽抽乐页面', hint: '确认抽抽乐界面已出现' },
  { id: 'costume', title: '核验服装免费抽取', hint: '检查服装分类的免费机会' },
  { id: 'equipment', title: '核验装备免费抽取', hint: '检查装备分类的免费机会' },
  { id: 'summary', title: '复核当日结果', hint: '核对两类免费入口与余额' },
] as const;

type StageId = (typeof stages)[number]['id'];

export type BatchProgress = {
  stages: Record<StageId, { verified: boolean; detail: string; step: number | null }>;
  active: StageId | null;
};

export function batchProgress(run: Run, activity: Pick<Progress, 'detail' | 'waitSince'>): Progress | null {
  const batch = run.batch_progress;
  if (!batch) return null;
  const latest = run.steps.at(-1);
  const rows = stages.map(({ id, title, hint }): ProgressRow => {
    const stage = batch.stages[id];
    const row: ProgressRow = {id, title, hint, detail: stage.detail, stepNumber: stage.step,
      state: stage.verified ? 'done' : 'pending', label: stage.verified ? '已核验' : '待进行'};
    if (stage.verified || id !== batch.active) {
      if (!stage.verified && run.status !== 'running') row.label = '未核验';
      return row;
    }
    const running = run.status === 'running';
    const stopped = ['stopped', 'interrupted', 'error'].includes(run.status);
    return {...row, state: running ? 'current' : stopped ? 'attention' : 'recorded',
      label: running ? '进行中' : stopped ? '停在此处' : '未核验', stepNumber: latest?.number ?? row.stepNumber,
      detail: stopped && run.reason ? run.reason : row.detail || latest?.decision?.reason || activity.detail};
  });
  return {mode: 'stages', rows, current: rows.find(row => row.id === batch.active) || null,
    summary: `已核验 ${rows.filter(row => row.state === 'done').length} / ${rows.length} 个阶段`, ...activity};
}
