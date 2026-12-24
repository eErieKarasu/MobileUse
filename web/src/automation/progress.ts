import { appPresentations } from './apps/index.ts';
import type {Event, Run, Step} from './types';

export type ProgressRow = {
  id: string;
  title: string;
  detail: string;
  state: 'done' | 'current' | 'pending' | 'attention' | 'recorded';
  label: string;
  stepNumber: number | null;
  hint?: string;
};

export type Progress = {
  mode: 'stages' | 'plan' | 'steps';
  rows: ProgressRow[];
  current: ProgressRow | null;
  summary: string;
  detail: string;
  waitSince: string | null;
};

const actionNames: Record<string, string> = {
  tap: '点击', swipe: '滑动', back: '返回上一页', wait: '等待画面变化',
  finish: '确认任务完成', stop: '停止执行',
};

const phaseNames: Record<string, string> = {
  planner: '规划', locator: '定位', guard: '审查', final_guard: '执行前复核',
};

const eventNames: Record<string, string> = {
  launch_requested: '请求启动游戏', launch_preserved_receipt: '恢复上次抽取回执',
  workflow_receipt_wait: '等待游戏回执', observation_wait: '等待下一次画面观察',
  screen_recheck: '已复核操作前画面', replan: '重新规划本轮动作',
  candidate_rejected: '本轮动作未执行', target_rejected: '目标定位未通过',
  review_required: '请求执行检查', state_resync: '重新核对运行状态',
  workflow_handoff: '转入模型观察', workflow_observation_recheck: '复查当前游戏画面',
};

export function activityText(event: Event, run: Run): string {
  const phase = phaseNames[event.phase || ''] || '模型';
  switch (event.event) {
    case 'api_start': return `请求${phase}`;
    case 'api_reply': return `${phase}结果已返回`;
    case 'api_error': return `${phase}请求失败`;
    case 'launch_foreground': return event.phase === 'ready' ? '已确认游戏前台'
      : event.phase === 'timeout' ? '等待游戏前台超时' : '等待游戏进入前台';
    case 'action_requested':
    case 'receipt_navigation_requested': {
      const step = run.steps.find(s => s.number === event.step);
      if (event.event === 'receipt_navigation_requested' && !step?.decision) return '请求返回回执页面';
      return step ? `请求操作 · ${stepTitle(step)}` : '已请求设备输入';
    }
    case 'action_result': return event.outcome === 'unknown' ? '设备输入结果未知' : '设备输入已返回';
    case 'receipt_navigation_result': {
      const reason = run.steps.find(s => s.number === event.step)?.decision?.reason;
      const status = event.outcome === 'unknown' ? '设备输入结果未知' : '设备输入已返回';
      return reason ? `${reason} · ${status}` : status;
    }
    case 'effect_observed': return ({observed: '已观察到预期效果', unexpected: '出现非预期画面',
      no_effect: '未见预期效果'} as Record<string, string>)[event.outcome || ''] || '已记录操作效果';
    case 'workflow_observation': {
      const step = run.steps.find(s => s.number === event.step);
      return step?.decision?.reason || (event.scene ? '已识别游戏页面' : '正在辨认当前画面');
    }
    case 'target_review': return event.matched ? '目标位置核验通过' : '目标位置有变化';
    case 'receipt_navigation_decision': return event.reason || '恢复上次回执导航';
    case 'receipt_navigation_wait': return event.reason || run.steps.find(s => s.number === event.step)?.decision?.reason || '等待恢复画面';
    case 'task_end': return run.reason ? `${run.phase} · ${run.reason}` : run.phase;
    default: return eventNames[event.event] || '';
  }
}

function stepTitle(step: Step): string {
  const decision = step.decision || step.intent;
  const action = decision?.move?.action || step.dispatch?.action?.action;
  if (step.proposal_source === 'workflow' && decision?.reason) return decision.reason;
  if (action === 'tap' || action === 'swipe') {
    return decision?.target ? `${actionNames[action]}「${decision.target}」` : actionNames[action];
  }
  return actionNames[action || ''] || decision?.target || '观察游戏画面';
}

function expectedEffect(step: Step): string {
  const decision = step.decision || step.intent;
  const sent = decision?.move?.action === 'tap' && decision.target ? `已点击「${decision.target}」，` : '';
  const expected = step.decision?.expected_effect || step.intent?.expected_effect;
  if (!expected || expected.startsWith('Match workflow successor(s):')) return `${sent}等待画面确认操作效果`;
  return `${sent}等待确认：${expected}`;
}

function liveActivity(run: Run, step: Step | undefined) {
  const event = (step ? step.events : run.events).at(-1);
  let detail = run.phase;
  let waitSince: string | null = null;
  if (run.status !== 'running') return {detail: run.reason || run.phase, waitSince};
  if (!step && !event) return {detail: '等待第一条执行记录', waitSince};
  if (event?.event === 'api_start') {
    detail = `等待${phaseNames[event.phase || ''] || '模型'}结果`;
    waitSince = event.timestamp;
  } else if (event?.event === 'action_requested') {
    detail = '已请求设备输入，等待设备返回';
    waitSince = event.timestamp;
  } else if (event?.event === 'action_result' && step?.dispatch?.status === 'runtime_returned' && !step.effect) {
    detail = expectedEffect(step);
    waitSince = event.timestamp;
  } else if (event?.event === 'workflow_receipt_wait') {
    detail = '等待游戏回执，正在核验操作结果';
    waitSince = event.wait_since || event.timestamp;
  } else if (event?.event?.startsWith('receipt_navigation_')) {
    detail = activityText(event, run);
    if (event.event === 'receipt_navigation_wait' || event.event === 'receipt_navigation_requested') waitSince = event.timestamp;
  } else if (event?.event === 'observation_wait') {
    detail = step?.decision?.reason || '等待下一次画面观察';
    waitSince = event.timestamp;
  } else if (event?.event === 'launch_foreground' && event.phase === 'waiting') {
    detail = '等待目标应用进入前台';
    waitSince = event.wait_since || event.timestamp;
  } else if (event?.event === 'api_reply') {
    detail = `${phaseNames[event.phase || ''] || '模型'}结果已返回`;
  } else if (event?.event === 'replan' || event?.event === 'candidate_rejected') {
    detail = event.reason || '本轮动作未执行，正在重新规划';
  } else if (step && !event && !step.decision) {
    detail = step.screenshots.length ? '已取得本轮截图，正在分析画面' : '等待本轮观察结果';
  }
  return {detail, waitSince: waitSince || null};
}

function stepRow(step: Step, run: Run, latest: boolean): ProgressRow {
  const live = latest && run.status === 'running';
  const row: ProgressRow = {
    id: `step-${step.number}`, title: stepTitle(step), stepNumber: step.number,
    state: live ? 'current' : 'recorded', label: live ? '进行中' : '已记录', detail: '',
  };
  const assessment = step.effect;
  const decision = step.decision || step.intent;
  if (assessment?.outcome === 'observed') {
    return {...row, state: 'done', label: '效果已确认', detail: assessment.evidence};
  }
  if (assessment?.outcome === 'unexpected' || assessment?.outcome === 'no_effect') {
    const label = assessment.outcome === 'unexpected' ? '画面与预期不符' : '未见预期效果';
    return {...row, state: 'attention', label, detail: assessment.evidence};
  }
  if (step.dispatch?.status === 'unknown') {
    return {...row, state: 'attention', label: '输入结果未知', detail: '设备输入结果未能确认'};
  }
  if (step.dispatch) {
    const label = step.dispatch.status === 'requested' ? '已请求输入' : '效果待确认';
    return {...row, label, detail: live ? liveActivity(run, step).detail : '这次输入尚无可核对的效果记录'};
  }
  const rejection = step.events.filter(event =>
    ['replan', 'candidate_rejected', 'target_rejected'].includes(event.event)).at(-1);
  if (rejection) return {...row, state: 'attention', label: '未执行', detail: rejection.reason || ''};
  if (latest && run.status === 'completed' && decision?.move?.action === 'finish') {
    return {...row, state: 'done', label: '完成已确认', detail: run.reason};
  }
  if (latest && ['stopped', 'error', 'interrupted'].includes(run.status)) {
    return {...row, state: 'attention', label: '停在此处', detail: run.reason};
  }
  if (live) return {...row, detail: liveActivity(run, step).detail};
  const label = decision?.move?.action === 'wait' ? '等待记录' : decision ? '未执行' : '观察记录';
  return {...row, label, detail: decision?.observation || ''};
}

export function getProgress(run: Run): Progress {
  const latest = run.steps.at(-1);
  const activity = liveActivity(run, latest);
  const appProgress = appPresentations.get(run.game)?.progress?.(run, activity);
  if (appProgress) return appProgress;
  // Hybrid workflows can return to a fixed node after a model recovery plan.
  // A saved recovery plan no longer describes execution in that node.
  if (run.subgoals.length && latest?.proposal_source !== 'workflow') {
    const rows = run.subgoals.map((goal): ProgressRow => {
      const active = goal.state === 'active';
      const verified = goal.state === 'verified';
      const evidence = run.progress.verified_subgoals?.[goal.id]?.evidence;
      const step = run.steps.filter(s => s.subgoal_id === goal.id).at(-1);
      const row: ProgressRow = {
        id: goal.id, title: goal.goal, detail: goal.expected_evidence, state: 'pending',
        label: '待进行', stepNumber: step?.number ?? null,
      };
      if (verified) return {...row, state: 'done', label: '已核验', detail: evidence || ''};
      if (!active) return row;
      const live = run.status === 'running';
      return {...row, state: live ? 'current' : 'recorded', label: live ? '进行中' : '未核验',
        detail: activity.detail, stepNumber: latest?.number ?? row.stepNumber};
    });
    const index = run.subgoals.findIndex(goal => goal.state === 'active');
    const current = rows[index] || null;
    const verifiedCount = rows.filter(row => row.state === 'done').length;
    const summary = current && run.status === 'running' ? `计划第 ${index + 1} / ${rows.length} 步`
      : `已核验 ${verifiedCount} / ${rows.length} 个目标`;
    return {mode: 'plan', rows, current, summary, ...activity};
  }
  const rows = run.steps.map(step => stepRow(step, run, step === latest));
  return {mode: 'steps', rows, current: rows.at(-1) || null,
    summary: latest ? `第 ${latest.number} 轮执行` : '尚无执行步骤', ...activity};
}
