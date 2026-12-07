import { useEffect, useState } from 'react';
import { ArrowRight, ArrowUp, Check, CircleNotch, Clock, ClockCounterClockwise, Screencast, Sparkle, Stack, WarningCircle } from '@phosphor-icons/react';
import { read } from '../shared/api';
import { AppBadge } from '../automation/AppBadge';
import { gameDisplayName } from '../automation/catalog';
import type { DeviceSnapshot } from '../devices/useDevices';
import './home-activity.css';

type Activity = {
  id: string; kind: 'chat' | 'game' | 'mirror'; title: string; status: string; detail: string;
  started_at: number | null; updated_at: number | null; serial: string | null; href: string | null;
  game?: string; game_name?: string; task_index?: number; task_total?: number;
};
type ActivityFeed = { active: Activity | null; recent: Activity[]; has_more?: boolean };
const previewSize = 3;
const pageSize = 12;
const statusNames: Record<string, string> = {
  starting: '正在启动', running: '执行中', stopping: '正在停止', completed: '已完成', finished: '已结束',
  stopped: '已停止', failed: '失败', error: '异常', interrupted: '已中止', dry_run: '预演', unconfirmed: '待确认',
};
const time = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Shanghai' });
const day = new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric', timeZone: 'Asia/Shanghai' });
const fullDay = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai' });
function dateLabel(seconds: number, now: number) {
  const date = new Date(seconds * 1000);
  const stamp = fullDay.format(date);
  const today = fullDay.format(now);
  if (stamp === today) return time.format(date);
  const datePart = stamp === fullDay.format(now - 86400000) ? '昨天'
    : stamp.slice(0, 4) === today.slice(0, 4) ? day.format(date) : stamp;
  return datePart + ' ' + time.format(date);
}
function elapsed(seconds: number | null, now: number) {
  if (seconds === null) return '';
  const span = Math.max(0, Math.floor(now / 1000 - seconds));
  const minutes = Math.floor(span / 60);
  if (minutes >= 60) return Math.floor(minutes / 60) + ' 小时' + (minutes % 60 ? ' ' + minutes % 60 + ' 分钟' : '');
  if (minutes) return span % 60 ? minutes + ' 分 ' + span % 60 + ' 秒' : minutes + ' 分钟';
  return span + ' 秒';
}

function reviewHref(row: Activity) {
  const query = new URLSearchParams(row.href?.slice(2));
  if (row.kind !== 'game' || !query.has('launch')) return row.href || undefined;
  // A launch can acquire its first journal after the activity link was opened.
  query.set('review', '1');
  return '#?' + query;
}

function ActiveTask({ row, source, now }: { row: Activity; source: string; now: number }) {
  const duration = elapsed(row.started_at, now);
  const game = row.game && gameDisplayName(row.game, row.game_name);
  const { task_index: index, task_total: total } = row;
  const counted = index !== undefined && total !== undefined && Number.isInteger(index)
    && Number.isInteger(total) && index > 0 && index <= total;
  const queued = row.kind === 'game' && counted && total > 1;
  const name = queued ? '任务队列' : row.title;
  const title = game && game !== name ? game + ' · ' + name : name;
  const detail = queued ? (row.status === 'starting' ? '正在启动：' : '正在执行：') + row.title : row.detail;
  return <div className="active-task">
    <div className="active-task-icon" aria-hidden="true">
      {row.kind === 'game' ? <AppBadge gameId={row.game || ''}/> : <Sparkle/>}
    </div>
    <div className="active-task-copy">
      <h3>{row.href ? <a href={reviewHref(row)} title={row.kind === 'chat' ? '查看对话' : '查看进度'}>{title}<ArrowRight aria-hidden="true"/></a> : title}</h3>
      {detail && <p title={row.detail || undefined}>{detail}</p>}
      {source && <small>{source}</small>}
    </div>
    <div className="active-task-badge">
      <CircleNotch aria-hidden="true"/>
      <span>{statusNames[row.status] || row.status}{duration && ' · 已用 ' + duration}</span>
    </div>
    {counted && <div className="active-task-progress">
      <progress value={index} max={total} aria-label="当前任务在队列中的位置" aria-valuetext={`第 ${index} 项，共 ${total} 项任务`}/>
      <span>第 {index} / {total} 项任务</span>
    </div>}
  </div>;
}

function RecentRow({ row, source, now, expanded }: { row: Activity; source: string; now: number; expanded: boolean }) {
  const status = statusNames[row.status] || row.status;
  const Icon = row.kind === 'game' ? Stack : row.kind === 'mirror' ? Screencast : Sparkle;
  const duration = row.kind === 'mirror' && row.updated_at != null ? elapsed(row.started_at, row.updated_at * 1000) : '';
  const showDetail = row.kind !== 'mirror' && (expanded || !row.href) && row.detail && row.detail !== status;
  const content = <>
    <span className="recent-kind" aria-hidden="true"><Icon/></span>
    <span className="recent-copy"><strong>{row.title}{duration && '（' + duration + '）'}</strong>
      <small>{source}</small>{showDetail && <small>{row.detail}</small>}
    </span>
    <span className="recent-status" data-status={row.status} title={row.detail || status}>
      {row.status === 'completed' && <Check weight="bold" aria-hidden="true"/>}{status}
    </span>
    {row.updated_at != null && <time dateTime={new Date(row.updated_at * 1000).toISOString()}>{dateLabel(row.updated_at, now)}</time>}
  </>;
  return row.href ? <a className="recent-activity-row" href={reviewHref(row)}>{content}</a> : <div className="recent-activity-row">{content}</div>;
}

export function HomeActivity({ devices }: { devices: DeviceSnapshot | null }) {
  const serial = devices?.serial;
  const [allDevices, setAllDevices] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [count, setCount] = useState(pageSize);
  const limit = expanded ? count : previewSize;
  const scope = serial && !allDevices ? serial : '';
  const query = new URLSearchParams({ limit: String(limit) });
  if (scope) query.set('serial', scope);
  const path = devices ? '/api/home/activity?' + query : '';
  const [result, setResult] = useState<{ scope: string; path: string; data: ActivityFeed } | null>(null);
  const [error, setError] = useState('');
  const [now, setNow] = useState(Date.now);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    setError('');
    if (!path) return;
    const abort = new AbortController();
    let timer: number;
    async function poll() {
      try {
        const data = await read<ActivityFeed>(path, AbortSignal.any([abort.signal, AbortSignal.timeout(10000)]));
        if (abort.signal.aborted) return;
        setResult({ scope, path, data }); setError(''); setNow(Date.now());
      } catch {
        if (abort.signal.aborted) return;
        setError('暂时无法读取活动记录。');
      }
      timer = window.setTimeout(poll, 3000);
    }
    void poll();
    return () => { abort.abort(); window.clearTimeout(timer); };
  }, [scope, path, retry]);
  const data = result?.scope === scope ? result.data : null;
  const current = data?.active;
  const active = current && (!serial || current.serial === serial) ? current : null;
  const recent = data && current && !active ? [current, ...data.recent] : data?.recent || [];
  function deviceName(row: Activity) {
    if (!row.serial) return '设备未记录';
    if (row.serial === devices?.device?.serial) return devices.device.name || row.serial;
    return devices?.devices.find(item => item.serial === row.serial)?.name || row.serial;
  }
  function source(row: Activity) {
    if (row.kind === 'chat') return 'AI 操作 · ' + deviceName(row);
    if (row.kind === 'mirror') return '手动控制 · ' + deviceName(row);
    const parts = ['应用自动化', row.game && gameDisplayName(row.game, row.game_name)];
    if (!scope || row.serial !== scope) parts.push(deviceName(row));
    return parts.filter(Boolean).join(' · ');
  }
  useEffect(() => {
    if (!active) return;
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [active?.id]);
  const visibleRows = recent.slice(0, limit);
  const hasMore = !!data?.has_more || recent.length > limit;
  const inFlight = result?.path !== path && !error;
  return <>
    <section className="ui-card active-task-card" aria-labelledby="home-current-title">
      <h2 id="home-current-title">正在执行</h2>
      {active ? <ActiveTask row={active} source={scope ? '' : deviceName(active)} now={now}/>
        : <div className="active-task-idle" role="status"><Clock aria-hidden="true"/>
          <span>{!data ? error ? '执行状态暂不可用' : '正在读取执行状态…' : '当前没有执行中的任务'}</span>
        </div>}
    </section>
    <section className="ui-card recent-activity-card" aria-labelledby="home-activity-title">
      <header className="recent-activity-head">
        <h2 id="home-activity-title">最近活动</h2>
        <div className="recent-activity-actions">
          {serial && (expanded || allDevices) && <select className="ui-field" aria-label="活动设备范围" value={allDevices ? 'all' : 'current'}
            onChange={event => { setAllDevices(event.target.value === 'all'); setCount(pageSize); }}>
            <option value="current">当前设备</option><option value="all">全部设备</option>
          </select>}
          {(expanded || hasMore || serial) && <button className="activity-view-link" aria-expanded={expanded} aria-controls="home-recent-list"
            onClick={() => { setExpanded(!expanded); setCount(pageSize); }}>
            {expanded ? '收起' : '查看全部'}{expanded ? <ArrowUp aria-hidden="true"/> : <ArrowRight aria-hidden="true"/>}
          </button>}
        </div>
      </header>
      {error && <p className="activity-alert" role="alert"><WarningCircle aria-hidden="true"/>{error}<button onClick={() => setRetry(value => value + 1)}>重试</button></p>}
      <div id="home-recent-list">
        {visibleRows.length > 0 ? <ul className="recent-activity-list">{visibleRows.map(row => <li key={row.kind + row.id}>
          <RecentRow row={row} source={source(row)} now={now} expanded={expanded}/>
        </li>)}</ul> : data ? <div className="recent-empty">
          <ClockCounterClockwise aria-hidden="true"/><span>暂无活动记录</span>
          {devices?.device && <a className="activity-view-link" href="#?view=chat">开始 AI 对话<ArrowRight aria-hidden="true"/></a>}
        </div> : !error && <p className="recent-empty" role="status">正在读取活动…</p>}
        {expanded && hasMore && <button className="ui-button recent-more" disabled={inFlight} onClick={() => setCount(count + pageSize)}>
          {inFlight ? '正在读取…' : '显示更多'}
        </button>}
      </div>
    </section>
  </>;
}
