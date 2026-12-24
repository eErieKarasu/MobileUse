import { memo, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  CaretDown, CheckCircle, CircleNotch, Clock, Eye, MagnifyingGlassPlus, X,
  PaperPlaneTilt, PauseCircle, Prohibit, Question,
  SkipForwardCircle, StopCircle, WarningCircle,
  type Icon,
} from '@phosphor-icons/react';
import { goalVerification, type ChatExecution, type StepPreview } from './phoneChatState';
import { duration, elapsedMs, timelineRows, type TimelineRow } from './executionTimeline';
import { LiveStatus } from './PhoneMode';
import './agent-execution.css';

type Status = { label: string; icon: Icon; tone: 'neutral' | 'active' | 'success' | 'danger' };
const running: Status = { label: '正在执行', icon: CircleNotch, tone: 'active' };
const stopping: Status = { label: '正在停止', icon: PauseCircle, tone: 'active' };
const asking: Status = { label: '等你回复', icon: Question, tone: 'neutral' };
const unverified: Status = { label: '结果未核验', icon: Question, tone: 'neutral' };

function taskStatus(execution: ChatExecution): Status {
  switch (execution.status) {
    case 'running': return running;
    case 'stopping': return stopping;
    case 'stopped':
      if (execution.steps.at(-1)?.action === 'ask') return asking;
      return { label: '已停止', icon: StopCircle, tone: 'neutral' };
    case 'failed': return { label: '执行失败', icon: WarningCircle, tone: 'danger' };
    case 'completed':
      return goalVerification(execution) === 'verified'
        ? { label: '已完成', icon: CheckCircle, tone: 'success' } : unverified;
  }
}

const actionLabels: Record<string, string> = {
  observe: '观察设备画面', tap: '点击', swipe: '滑动', back: '返回', home: '返回桌面', recents: '显示最近任务',
  launch_app: '打开应用', search: '搜索关键词', text: '输入文字', wait: '等待画面', finish: '核对完成结果', stop: '停止操作', ask: '需要你确认',
};
const effectLabels = { matched: '符合预期', mismatch: '与预期不符', unclear: '暂无法确认' } as const;

function stepStatus(step: TimelineRow, active: boolean): Status {
  switch (step.status) {
    case 'reviewing':
      if (!active) return { label: '审查记录', icon: Eye, tone: 'neutral' };
      return { ...running, label: step.action === 'observe' ? '观察中' : '审查中' };
    case 'executing':
      if (step.action === 'wait') return active ? { ...running, label: '等待中' } : { label: '等待记录', icon: Clock, tone: 'neutral' };
      return active ? { ...running, label: '执行中' } : { label: '执行记录', icon: PaperPlaneTilt, tone: 'neutral' };
    case 'verifying':
      return active ? { ...running, label: '核验中' } : { label: '核验记录', icon: Eye, tone: 'neutral' };
    case 'executed':
      if (step.effect === 'matched') return { label: '效果已核对', icon: CheckCircle, tone: 'success' };
      if (step.effect === 'mismatch') return { label: '效果不符', icon: WarningCircle, tone: 'danger' };
      if (step.effect === 'unclear') return { label: '效果待确认', icon: Question, tone: 'neutral' };
      return step.action === 'wait' ? { label: '已等待', icon: Clock, tone: 'neutral' }
        : { label: '已发送', icon: PaperPlaneTilt, tone: 'neutral' };
    case 'skipped': return { label: '已跳过', icon: SkipForwardCircle, tone: 'neutral' };
    case 'blocked': return { label: '已拦截', icon: Prohibit, tone: 'danger' };
    case 'verified': return { label: '已核验', icon: CheckCircle, tone: 'success' };
    case 'unverified': return { label: '未获确认', icon: Question, tone: 'neutral' };
    case 'interrupted': return step.action === 'ask' ? asking : { label: '已中止', icon: StopCircle, tone: 'neutral' };
    case 'failed': return { label: '失败', icon: WarningCircle, tone: 'danger' };
  }
}

function StatusIcon({ status }: { status: Status }) {
  const Icon = status.icon;
  return <Icon className={Icon === CircleNotch ? 'agent-spinner' : undefined} aria-hidden="true"/>;
}

function useClock(execution: ChatExecution | null) {
  const active = execution?.status === 'running' || execution?.status === 'stopping';
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [active, execution?.id]);
  return now;
}

function Elapsed({ ms }: { ms: number }) {
  if (ms < 1000) return <time className="agent-elapsed" dateTime={`PT${ms / 1000}S`} aria-live="off">{duration(ms)}</time>;
  const seconds = Math.floor(ms / 1000);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  const text = [hours ? hours + ' 小时' : '', minutes || hours ? minutes + ' 分' : '', seconds % 60 + ' 秒'].filter(Boolean).join(' ');
  return <time className="agent-elapsed" dateTime={`PT${seconds}S`} aria-live="off" aria-label={'已用 ' + text}>{text}</time>;
}

function StepDetails({ row, number }: { row: TimelineRow; number: number }) {
  const matched = row.status === 'verified' || row.effect === 'matched';
  const phases = Object.entries(row.breakdown ?? {}).filter(([, ms]) => ms > 0);
  const details = [
    ['观察信息', row.observation],
    ['预期变化', !matched && row.expected],
    ['执行审查', row.review],
    ['操作效果', !matched && row.effect && effectLabels[row.effect]],
    [row.slot === 'submit' && ['verified', 'executed'].includes(row.status) ? '操作回执' : '核验依据', row.evidence],
  ].filter(([, value]) => value);
  return <section className="agent-step-facts">
    <h4><span>{number}. {row.title || actionLabels[row.action] || row.action}</span>
      {row.elapsedMs != null && <time>{duration(row.elapsedMs)}</time>}
    </h4>
    {phases.length > 0 && <div className="agent-phase-times">
      {phases.map(([name, ms]) => <span key={name}>{name} {duration(ms)}</span>)}
    </div>}
    <dl>{details.map(([label, value]) => <div key={String(label)}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    {row.receipt && <details className="agent-probes">
      <summary>操作回执</summary><p>{row.receipt}</p>
    </details>}
    {!!row.attempts?.length && <details className="agent-probes">
      <summary>诊断记录（{row.attempts.length}）</summary>
      <ul>{row.attempts.map(({ reason, elapsed_ms }, index) =>
        <li key={index}>{reason} <time>{duration(elapsed_ms)}</time></li>)}</ul>
    </details>}
  </section>;
}

function FramePreview({ preview, title }: { preview: StepPreview; title: string }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [expired, setExpired] = useState(false);
  const [ratio, setRatio] = useState(1);
  const [hover, setHover] = useState<{ top: number; left: number; width: number } | null>(null);
  useEffect(() => {
    if (!hover) return;
    const hide = () => setHover(null);
    const escape = (event: KeyboardEvent) => { if (event.key === 'Escape') hide(); };
    window.addEventListener('scroll', hide, true);
    window.addEventListener('resize', hide);
    window.addEventListener('keydown', escape);
    return () => {
      window.removeEventListener('scroll', hide, true);
      window.removeEventListener('resize', hide);
      window.removeEventListener('keydown', escape);
    };
  }, [hover]);
  function peek(element: HTMLButtonElement) {
    if (!window.matchMedia('(hover: hover)').matches) return;
    const rect = element.getBoundingClientRect();
    const width = Math.min(540, rect.left - 32, window.innerHeight * .72 * ratio);
    if (width < 160) return;
    setHover({
      width, left: rect.left - width - 16,
      top: Math.max(12, Math.min(rect.top + (rect.height - width / ratio) / 2, window.innerHeight - width / ratio - 12)),
    });
  }
  const src = '/api/chat/previews/' + encodeURIComponent(preview.key);
  const point = preview.point;
  const label = point ? title + ' · 点击位置' : '搜索结果页截图';
  const marker = point && <i aria-hidden="true" style={{ left: point[0] * 100 + '%', top: point[1] * 100 + '%' }}/>;
  // A fixed 7:4 viewport shows the neighbourhood of a tap. Clamp it to
  // the frame edges and project the marker through the same crop.
  const height = point ? Math.min(.2, .8 * ratio / 1.75) : Math.min(1, ratio / 1.75);
  const width = 1.75 * height / ratio;
  const left = point ? Math.max(0, Math.min(point[0] - width / 2, 1 - width)) : (1 - width) / 2;
  const top = point ? Math.max(0, Math.min(point[1] - height / 2, 1 - height)) : 0;
  if (expired) return null;
  return <>
    <button type="button" className="agent-preview" aria-label={'放大查看' + label}
      onMouseEnter={event => peek(event.currentTarget)} onMouseLeave={() => setHover(null)}
      onFocus={event => { if (event.currentTarget.matches(':focus-visible')) peek(event.currentTarget); }}
      onBlur={() => setHover(null)} onClick={() => { setHover(null); dialog.current?.showModal(); }}>
      <span className="agent-thumb">
        <img src={src} loading="lazy" alt="" onError={() => setExpired(true)}
          onLoad={({ currentTarget: img }) => setRatio(img.naturalWidth / img.naturalHeight)}
          style={{ width: 100 / width + '%', height: 100 / height + '%', left: -100 * left / width + '%', top: -100 * top / height + '%' }}/>
        {point && <i aria-hidden="true" style={{ left: 100 * (point[0] - left) / width + '%', top: 100 * (point[1] - top) / height + '%' }}/>}
      </span>
      <MagnifyingGlassPlus aria-hidden="true"/>
    </button>
    {hover && createPortal(<span className="agent-frame agent-peek" aria-hidden="true" style={hover}>
      <img src={src} alt=""/>{marker}
    </span>, document.body)}
    <dialog ref={dialog} aria-label={label} className="agent-preview-dialog"
      onClick={event => { if (event.target === event.currentTarget) dialog.current?.close(); }}>
      <header><strong>{label}</strong><button type="button" aria-label="关闭截图" onClick={() => dialog.current?.close()}><X/></button></header>
      <span className="agent-frame"><img src={src} loading="lazy" alt={label} onError={() => setExpired(true)}/>{marker}</span>
    </dialog>
  </>;
}

function StepRow({ row, active }: { row: TimelineRow; active: boolean }) {
  const status = stepStatus(row, active);
  const live = status.tone === 'active';
  const title = row.title || actionLabels[row.action] || row.action;
  const hideLabel = status.tone === 'success' || (live && title.startsWith('正在'));
  return <li className="agent-step-row" aria-current={live ? 'step' : undefined} data-tone={status.tone}>
    <span className="agent-step-marker"><StatusIcon status={status}/></span>
    <span className="agent-step-title">{title}
      <small className={hideLabel ? 'sr-only' : 'agent-step-state'}>{status.label}</small>
    </span>
    {row.elapsedMs != null && <time className="agent-row-time" aria-live="off">{duration(row.elapsedMs)}</time>}
    {row.preview && <FramePreview preview={row.preview} title={title} key={row.preview.key}/>}
  </li>;
}

export const AgentSteps = memo(function AgentSteps({ execution }: { execution: ChatExecution | null }) {
  const now = useClock(execution);
  if (!execution) return <section className="agent-steps" aria-label="执行步骤">
    <div className="agent-steps-status" data-tone="active"><StatusIcon status={running}/><strong>正在发送指令…</strong></div>
  </section>;
  const status = taskStatus(execution);
  const active = execution.status === 'running';
  const rows = timelineRows(execution, now);
  const latest = rows.at(-1);
  const step = execution.steps.at(-1);
  return <section className="agent-steps" aria-label="执行步骤">
    <span className="sr-only" role="status">{active && latest
      ? `第 ${rows.length} 步，${latest.title}，${stepStatus(latest, active).label}` : status.label}</span>
    <div className="agent-steps-status" data-tone={status.tone}>
      <StatusIcon status={status}/><strong>{active && step?.action === 'search' ? '正在搜索' : status.label}</strong>
      <Elapsed ms={elapsedMs(execution, now)}/>
    </div>
    {execution.live && <LiveStatus live={execution.live} status={execution.status}/>}
    {rows.length ? <>
      <ol className="agent-step-list" aria-label="实际执行步骤">
        {rows.map((row, index) => <StepRow key={index} row={row} active={active && row === latest}/>)}
      </ol>
      <details className="agent-details">
        <summary><CaretDown aria-hidden="true"/><span>查看执行详情</span><span>收起执行详情</span></summary>
        {rows.map((row, index) => <StepDetails key={index} row={row} number={index + 1}/>)}
      </details>
    </> : <p className="agent-no-steps">{active ? (execution.live ? '正在准备实时任务…' : '正在准备操作…') : '本次任务未保留步骤记录'}</p>}
  </section>;
});
