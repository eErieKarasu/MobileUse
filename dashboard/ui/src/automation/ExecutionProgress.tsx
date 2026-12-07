import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Check, CircleNotch, Clock, ListBullets, ListChecks, Warning, WarningCircle } from '@phosphor-icons/react';
import { activityText, getProgress } from './progress';
import type { Run } from './types';
import './progress-panel.css';

type ProgressProps = {
  run: Run;
  taskLabel?: string;
  selected: number | null;
  onChoose: (number: number) => void;
};

const timeFormat = new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false, timeZone: 'Asia/Shanghai'});
const statusLabels: Record<string, string> = {
  running: '进行中', completed: '已完成', stopped: '已停止', interrupted: '已中止',
  error: '异常', dry_run: '预演', unconfirmed: '状态未确认',
};

export function ExecutionProgress({ run, taskLabel, selected, onChoose }: ProgressProps) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (run.status !== 'running') return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [run.status]);
  const { mode, rows, current, detail, summary, waitSince } = getProgress(run);
  const list = useRef<HTMLOListElement>(null);
  const feed = useRef<HTMLOListElement>(null);
  const followFeed = useRef(true);
  const [chosenRow, setChosenRow] = useState<string | null>(null);
  const selectedRow = selected === null ? null : rows.find(row => row.id === chosenRow && row.stepNumber === selected)
    || rows.find(row => row.stepNumber === selected);
  const focusId = selectedRow?.id || current?.id;
  useLayoutEffect(() => {
    const viewport = list.current;
    const row = viewport?.querySelector<HTMLElement>('[data-focus="true"]');
    if (!viewport || !row) return;
    const top = row.offsetTop;
    if (top < viewport.scrollTop || top + row.offsetHeight > viewport.scrollTop + viewport.clientHeight) {
      viewport.scrollTop = top - (viewport.clientHeight - row.offsetHeight) / 2;
    }
  }, [focusId, run.status, taskLabel]);
  useLayoutEffect(() => {
    const viewport = feed.current;
    if (viewport && followFeed.current) viewport.scrollTop = viewport.scrollHeight;
  }, [run, taskLabel]);
  const verified = rows.filter(row => row.state === 'done').length;
  const hasTotal = mode !== 'steps' && rows.length > 0;
  const percent = hasTotal ? Math.round(verified / rows.length * 100) : undefined;
  const waitSeconds = waitSince ? Math.floor((now - Date.parse(waitSince)) / 1000) : 0;
  const recent = run.events.map(event => ({event, text: activityText(event, run)})).filter(item => item.text).slice(-6);
  const elapsed = run.stats.elapsed_seconds ?? (run.status === 'running' && run.started_at ? (now - Date.parse(run.started_at)) / 1000 : null);
  const seconds = elapsed !== null && Number.isFinite(elapsed) ? Math.max(0, Math.floor(elapsed)) : null;
  return <section className="execution-card ui-card" data-state={run.status} aria-label="执行进度">
    <header className="execution-heading">
      <h2><ListChecks size={20} aria-hidden="true"/>执行进度</h2>
      <div className="execution-meta">
        {seconds !== null && <span className="execution-duration" title="运行用时"><Clock size={16} aria-label="用时"/>
          {String(Math.floor(seconds / 60)).padStart(2, '0')}:{String(seconds % 60).padStart(2, '0')}</span>}
        <span className="execution-state" data-state={run.status}>
          {run.status === 'running' ? <CircleNotch size={14} aria-hidden="true"/> : <i aria-hidden="true"/>}{statusLabels[run.status] || run.status}
        </span>
      </div>
      <strong className="execution-percent" title={summary}>{hasTotal ? `${percent}%` : run.latest_step ? `第 ${run.latest_step} 轮` : '—'}</strong>
    </header>
    {taskLabel && <p className="execution-task" role="status">{taskLabel}</p>}
    <div className="execution-rail" data-unknown={!hasTotal} role="progressbar" aria-label="任务进度"
      aria-valuenow={percent} aria-valuemin={0} aria-valuemax={100} aria-valuetext={summary} title={summary}>
      {hasTotal && <span style={{width: `${percent}%`}} />}
    </div>
    <div className="execution-body">
      <div className="execution-stage-area">
        {rows.length ? <ol className="execution-stages" aria-label={mode === 'steps' ? '实际执行步骤' : '任务阶段'} ref={list}>
          {rows.map(row => {
            const number = row.stepNumber;
            const reviewing = selectedRow?.id === row.id;
            const isCurrent = row.id === current?.id;
            let description = row.detail || row.hint || '';
            if (isCurrent && run.status === 'running' && waitSeconds > 0) description = `${description || detail} · 已等待 ${waitSeconds} 秒`;
            const content = <>
              <span className="execution-marker" aria-hidden="true">{row.state === 'done' ? <Check size={12} weight="bold" /> :
                row.state === 'attention' ? <Warning size={13} weight="bold" /> :
                row.state === 'current' ? <CircleNotch size={16} weight="bold" /> : null}</span>
              <span className="execution-stage-copy"><strong>{row.title}</strong>{description && <small>{description}</small>}</span>
              <span className="execution-stage-state">{row.label}</span>
            </>;
            return <li key={row.id} data-state={row.state} data-focus={row.id === focusId}
              data-selected={reviewing} aria-current={isCurrent && run.status === 'running' ? 'step' : undefined}>
              {number === null ? <div className="execution-stage" title={description}>{content}</div> :
                <button type="button" className="execution-stage" title={description}
                  aria-label={`查看第 ${number} 步：${row.title}`} aria-pressed={reviewing}
                  onClick={() => { setChosenRow(row.id); onChoose(number); }}>{content}</button>}
            </li>;
          })}
        </ol> : <p className="execution-empty">{detail || '等待第一条执行记录'}</p>}
      </div>
      <div className="execution-feed">
        <h3><ListBullets size={18} aria-hidden="true"/>运行动态</h3>
        {recent.length ? <ol aria-label="最近运行动态" ref={feed} onScroll={event => {
          const viewport = event.currentTarget;
          followFeed.current = viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop <= 1;
        }}>{recent.map(({event, text}, index) => {
          const stamp = Date.parse(event.timestamp);
          return <li key={`${event.timestamp}-${index}`}>
            <time dateTime={event.timestamp}>{Number.isFinite(stamp) ? timeFormat.format(stamp) : '—'}</time>
            <span title={text}>{text}</span>
          </li>;
        })}</ol> : <p className="execution-empty">等待运行事件</p>}
      </div>
    </div>
    {run.reason && ['stopped', 'error', 'interrupted'].includes(run.status) && <p className="execution-reason">{run.reason}</p>}
  </section>;
}

export function WaitingProgress({ loading, error, launchNote }: { loading: boolean; error: string; launchNote?: string }) {
  return <section className="ui-card blank-panel">
    <h2><ListChecks/>执行进度</h2>
    <div role={error ? 'alert' : 'status'}>{error ? <WarningCircle/> : <Clock/>}
      <strong>{launchNote || (error ? '暂时无法读取执行状态' : loading ? '正在读取执行状态…' : '等待任务开始')}</strong>
      {error && <><p>{error}</p><button className="ui-button" onClick={() => location.reload()}>重试</button></>}
    </div>
  </section>;
}
