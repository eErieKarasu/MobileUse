import { memo, useEffect, useState } from 'react';
import {
  CaretDown, CheckCircle, Circle, CircleNotch, Clock, Eye,
  PaperPlaneTilt, PauseCircle, Prohibit, Question,
  SkipForwardCircle, StopCircle, WarningCircle,
  type Icon,
} from '@phosphor-icons/react';
import { goalVerification, type ChatExecution, type ChatExecutionStep } from './phoneChatState';
import './agent-execution.css';

type Status = { label: string; icon: Icon; tone: 'neutral' | 'active' | 'success' | 'danger' };
const running: Status = { label: '正在执行', icon: CircleNotch, tone: 'active' };
const stopping: Status = { label: '正在停止', icon: PauseCircle, tone: 'active' };
const unverified: Status = { label: '结果未核验', icon: Question, tone: 'neutral' };

function taskStatus(execution: ChatExecution): Status {
  switch (execution.status) {
    case 'running': return running;
    case 'stopping': return stopping;
    case 'stopped': return { label: '已停止', icon: StopCircle, tone: 'neutral' };
    case 'failed': return { label: '执行失败', icon: WarningCircle, tone: 'danger' };
    case 'completed':
      return goalVerification(execution) === 'verified'
        ? { label: '已完成', icon: CheckCircle, tone: 'success' } : unverified;
  }
}

const actionLabels: Record<string, string> = {
  observe: '观察设备画面', tap: '点击', swipe: '滑动', back: '返回', home: '返回桌面',
  launch_app: '打开应用', search: '搜索关键词', text: '输入文字', wait: '等待画面', finish: '核对完成结果', stop: '停止操作',
};
const effectLabels = { matched: '符合预期', mismatch: '与预期不符', unclear: '暂无法确认' } as const;

function stepStatus(step: ChatExecutionStep, active: boolean): Status {
  switch (step.status) {
    case 'reviewing':
      if (!active) return { label: '审查记录', icon: Eye, tone: 'neutral' };
      return { ...running, label: step.action === 'observe' ? '观察中' : '审查中' };
    case 'executing':
      if (step.action === 'wait') return active ? { ...running, label: '等待中' } : { label: '等待记录', icon: Clock, tone: 'neutral' };
      return active ? { ...running, label: '派发中' } : { label: '派发记录', icon: PaperPlaneTilt, tone: 'neutral' };
    case 'verifying':
      return active ? { ...running, label: '核验中' } : { label: '核验记录', icon: Eye, tone: 'neutral' };
    case 'executed':
      if (step.effect === 'matched') return { label: '效果已核对', icon: CheckCircle, tone: 'success' };
      if (step.effect === 'mismatch') return { label: '效果不符', icon: WarningCircle, tone: 'danger' };
      if (step.effect === 'unclear') return { label: '效果待确认', icon: Question, tone: 'neutral' };
      return step.action === 'wait' ? { label: '已等待', icon: Clock, tone: 'neutral' }
        : { label: '已派发', icon: PaperPlaneTilt, tone: 'neutral' };
    case 'skipped': return { label: '已跳过', icon: SkipForwardCircle, tone: 'neutral' };
    case 'blocked': return { label: '已拦截', icon: Prohibit, tone: 'danger' };
    case 'verified': return { label: '已核验', icon: CheckCircle, tone: 'success' };
    case 'unverified': return { label: '未获确认', icon: Question, tone: 'neutral' };
    case 'interrupted': return { label: '已中止', icon: StopCircle, tone: 'neutral' };
    case 'failed': return { label: '失败', icon: WarningCircle, tone: 'danger' };
  }
}

function StatusIcon({ status }: { status: Status }) {
  const Icon = status.icon;
  return <Icon className={Icon === CircleNotch ? 'agent-spinner' : undefined} aria-hidden="true"/>;
}

function Elapsed({ execution }: { execution: ChatExecution }) {
  const active = execution.status === 'running' || execution.status === 'stopping';
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!active) return;
    setNow(Date.now() / 1000);
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(timer);
  }, [active, execution.id]);
  const end = active ? now : execution.updated_at;
  if (!(execution.started_at > 0) || !(end > 0)) return null;
  const seconds = Math.max(0, Math.floor(end - execution.started_at));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  const duration = [hours ? hours + ' 小时' : '', minutes || hours ? minutes + ' 分' : '', seconds % 60 + ' 秒'].filter(Boolean).join(' ');
  return <time className="agent-elapsed" dateTime={`PT${seconds}S`} aria-live="off" aria-label={'已用 ' + duration}>{duration}</time>;
}

function StepRow({ step, active }: { step: ChatExecutionStep; active: boolean }) {
  const status = stepStatus(step, active);
  const inProgress = status.tone === 'active';
  const effect = step.effect ? effectLabels[step.effect]
    : step.status === 'executed' && step.action !== 'wait' ? '操作效果尚未确认' : undefined;
  const details = [
    ['画面观察', step.observation], ['预期变化', step.expected], ['执行审查', step.review],
    ['后续画面', effect], ['核验依据', step.evidence],
    ['已派发操作', step.receipts?.join('、')],
    ...(step.attempts ?? []).map(({ reason, elapsed_ms }, index) => [
      `核验记录 ${index + 1}`, `${reason}（${elapsed_ms < 1000 ? elapsed_ms + ' 毫秒' : (elapsed_ms / 1000).toFixed(2) + ' 秒'}）`,
    ]),
  ].filter(([, value]) => value);
  const row = <>
    <span className="agent-step-marker" data-tone={status.tone}><StatusIcon status={status}/></span>
    <span className="agent-step-title"><span className="sr-only">第 {step.number} 步，</span>{step.title || actionLabels[step.action] || step.action}</span>
    <small className={inProgress || step.status === 'verified' ? 'sr-only' : 'agent-step-state'} data-tone={status.tone}>{status.label}</small>
  </>;
  return <li aria-current={inProgress ? 'step' : undefined}>
    {details.length > 0 ? <details>
      <summary className="agent-step-row">{row}<CaretDown className="agent-step-caret" aria-hidden="true"/></summary>
      <dl className="agent-step-facts">{details.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    </details> : <div className="agent-step-row">{row}</div>}
  </li>;
}

export const AgentSteps = memo(function AgentSteps({ execution }: { execution: ChatExecution | null }) {
  if (!execution) return <section className="agent-steps" aria-label="执行步骤">
    <div className="agent-steps-status" data-tone="active"><StatusIcon status={running}/><strong>等待回执</strong></div>
  </section>;
  const status = taskStatus(execution);
  const active = execution.status === 'running' || execution.status === 'stopping';
  const latest = execution.steps.at(-1);
  const verificationPending = goalVerification(execution) === 'pending';
  return <section className="agent-steps" aria-label="执行步骤">
    <span className="sr-only" role="status">{active && latest
      ? `第 ${latest.number} 步，${latest.title}，${stepStatus(latest, active).label}` : ''}</span>
    <div className="agent-steps-status" data-tone={status.tone}>
      <StatusIcon status={status}/><strong>{status.label}</strong><Elapsed execution={execution}/>
    </div>
    {execution.steps.length > 0 ? <ol className="agent-step-list" aria-label="实际执行步骤">
      {execution.steps.map(step => <StepRow key={step.number} step={step} active={active}/>)}
    </ol> : <p className="agent-no-steps">{active ? '等待第一条步骤记录…' : '本次任务未保留步骤记录'}</p>}
    {verificationPending && <p className="agent-step-row agent-verification-pending">
      <Circle weight="fill" aria-hidden="true"/><span><span className="sr-only">任务目标状态，</span>核验任务结果</span>
      <small>待核验</small>
    </p>}
  </section>;
});
