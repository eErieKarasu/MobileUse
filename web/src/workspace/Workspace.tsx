import { useEffect, useMemo, useState } from 'react';
import { SidebarSimple } from '@phosphor-icons/react';
import { useSnapshot } from '../shared/useSnapshot';
import { buildCatalog, inTaskOrder, taskKeyForRun } from '../automation/catalog';
import type { TaskBinding } from '../automation/catalog';
import { WorkspaceNav, workspacePages, type WorkspacePage } from './WorkspaceNav';
import { TaskSetup } from '../automation/TaskSetup';
import { AppBadge } from '../automation/AppBadge';
import { useTaskLaunch } from '../automation/useTaskLaunch';
import { DeviceScreen, type CaptureTarget } from './DeviceScreen';
import { DeviceStatus } from '../devices/DeviceStatus';
import { MirrorPreferences } from '../remote-mirror/MirrorPreferences';
import { HomePage } from '../home/HomePage';
import { useDevices } from '../devices/useDevices';
import { resumeGame, taskScope, workspaceView } from './workspaceRoute';
import { ExecutionProgress, WaitingProgress } from '../automation/ExecutionProgress';
import { PhoneConversation } from '../phone-agent/PhoneConversation';
import type { ChatTarget } from '../phone-agent/chatTarget';
import type { Run, RunSummary } from '../automation/types';

const NO_RUNS: RunSummary[] = [];
const NO_BINDINGS: TaskBinding[] = [];

function stored(key: string) {
  try { return localStorage.getItem(key); } catch { return null; }
}

export function Workspace() {
  const connection = useDevices();
  const serial = connection.snapshot?.device?.serial;
  const [hash, setHash] = useState(() => location.hash.slice(1));
  const view = workspaceView(hash);
  const feed = useSnapshot<{ bindings: TaskBinding[]; runs?: RunSummary[] }>(
    view ? '/api/apps' : '/api/runs', view ? undefined : 'catalog');
  const runs = feed.data?.runs ?? NO_RUNS;
  const bindings = feed.data?.bindings ?? NO_BINDINGS;
  const games = useMemo(() => buildCatalog(bindings), [bindings]);
  const [watchedLaunch, setWatchedLaunch] = useState('');
  const [followedRun, setFollowedRun] = useState<{ scope: string; serial: string; game: string; id: string }>();
  const [drafts, setDrafts] = useState<Record<string, { ids: string[]; order: string[] }>>({});
  const [compact, setCompact] = useState(() => stored('mobileuse.compactNav') === 'true');
  const [navOpen, setNavOpen] = useState(false);
  const [capture, setCapture] = useState<{ runId: string; target: CaptureTarget } | null>(null);
  const [chatDrafts] = useState(() => new Map<string, string>());
  const [chatTarget, setChatTarget] = useState<ChatTarget | null>(null);
  const [liveChatTurn, setLiveChatTurn] = useState<string | null>(null);

  useEffect(() => {
    const sync = () => {
      const next = location.hash.slice(1);
      setHash(next);
      const nextLaunch = new URLSearchParams(next).get('launch');
      setWatchedLaunch(previous => previous === nextLaunch ? previous : '');
      setFollowedRun(previous => previous?.scope === taskScope(next) ? previous : undefined);
    };
    window.addEventListener('hashchange', sync);
    return () => window.removeEventListener('hashchange', sync);
  }, []);
  useEffect(() => {
    try {
      localStorage.setItem('mobileuse.compactNav', String(compact));
    } catch { /* The view also works with local storage disabled. */ }
  }, [compact]);

  const params = hash.startsWith('?') ? new URLSearchParams(hash.slice(1)) : null;
  const page = workspacePages.find(item => item.id === view);
  const chatting = page?.id === 'chat';
  const turn = chatting ? params?.get('turn') || null : null;
  const selectedSerial = connection.snapshot?.serial ?? null;
  const chatSerial = turn ? params?.get('serial') || null : selectedSerial;
  const otherChatDevice = !!turn && (!chatSerial || chatSerial !== selectedSerial);
  const historicalChat = !!turn && (otherChatDevice || turn !== liveChatTurn);
  const launchId = params?.get('launch') || '';
  const job = useTaskLaunch(launchId);
  const liveRuns = useMemo(() => runs.filter(r => r.status === 'running'
    && !!serial && r.serial === serial && taskKeyForRun(r, bindings)), [runs, bindings, serial]);
  const appId = params?.get('app');
  const active = liveRuns.find(r => !appId || r.game === appId);
  const launchedTask = job.record?.options;
  const scope = taskScope(hash);
  const lastViewed = followedRun?.scope === scope && followedRun.serial === serial ? followedRun : undefined;
  const gameId = launchedTask?.game_id || appId || active?.game || lastViewed?.game;
  const game = games.find(g => g.id === gameId) ?? games[0];
  const liveId = active?.game === game?.id ? active?.id : undefined;
  const isActiveLaunch = job.record?.status === 'starting' || job.record?.status === 'running';
  const reviewLaunch = !!launchId && params?.get('review') === '1';
  const currentLaunch = !!launchId && (reviewLaunch || watchedLaunch === launchId || isActiveLaunch);
  const historyId = params?.get('run');
  const id = page ? '' : launchId ? (currentLaunch && job.record?.run_id) || ''
    : historyId || liveId || lastViewed?.id || '';
  const detail = useSnapshot<Run>(id ? `/api/runs/${encodeURIComponent(id)}` + (historyId || reviewLaunch ? '?review=1' : '') : '', 'snapshot');

  // Keep the result on screen only for a run observed in this open workspace.
  useEffect(() => {
    if (isActiveLaunch) setWatchedLaunch(launchId);
    if (!launchId && liveId && gameId && serial) setFollowedRun({ scope, serial, game: gameId, id: liveId });
  }, [scope, launchId, isActiveLaunch, liveId, gameId, serial]);

  useEffect(() => {
    if (location.hash.slice(1) !== hash) return;
    const oldRunLink = hash && !hash.startsWith('?');
    const oldLaunch = job.record && !job.pending && !currentLaunch;
    const unknownApp = !historyId && appId && feed.data && !games.some(g => g.id === appId);
    if (!oldRunLink && !oldLaunch && !unknownApp) return;
    const nextParams = new URLSearchParams();
    if (game) nextParams.set('app', game.id);
    if (page) nextParams.set('view', page.id);
    const next = nextParams.size ? '?' + nextParams : '';
    history.replaceState(null, '', next ? '#' + next : location.pathname + location.search);
    setHash(next);
  }, [hash, currentLaunch, job.record, job.pending, appId, feed.data, games, game, page, historyId]);

  function navigate(next: string) {
    if (location.hash.slice(1) !== next) location.hash = next;
    setHash(next);
    setNavOpen(false);
  }
  function chooseApp(gameId: string) {
    if (page || game?.id !== gameId) setCapture(null);
    if (page && game?.id === gameId) {
      navigate(resumeGame(hash, gameId));
      return;
    }
    if (game?.id === gameId && job.pending) { jump('task-config'); return; }
    navigate('?' + new URLSearchParams({ app: gameId }));
  }
  function choosePage(nextPage: WorkspacePage) {
    const next = new URLSearchParams(params ?? undefined);
    next.delete('turn');
    next.delete('serial');
    next.set('view', nextPage);
    navigate('?' + next);
  }
  const choices = game?.tasks.filter(task => task.binding.kind !== 'unavailable') ?? [];
  const accepted = launchedTask && 'tasks' in launchedTask ? launchedTask.tasks
    : launchedTask && choices.filter(t => t.taskId === launchedTask.task_id && t.binding.kind === launchedTask.kind).map(t => t.key);
  const initialTask = choices.find(task => task.key === params?.get('task'));
  const activeKey = !launchId && active && taskKeyForRun(active, bindings);
  const draft = game && drafts[game.id];
  const launchSelection = job.pending || (currentLaunch && !draft) ? accepted : undefined;
  const orderedChoices = inTaskOrder(inTaskOrder(choices, draft?.order), launchSelection);
  const defaultSelection = initialTask ? [initialTask.key] : choices.map(task => task.key);
  const selectedIds = (activeKey ? [activeKey] : undefined) ?? launchSelection ?? draft?.ids ?? defaultSelection;
  const selected = orderedChoices.filter(task => selectedIds.includes(task.key)).map(task => task.key);
  const progress = currentLaunch ? job.record?.tasks : undefined;
  const stage = progress?.find(item => item.status === 'running' || item.status === 'failed')
    ?? progress?.find(item => item.status === 'pending') ?? progress?.at(-1);
  const stageName = stage && choices.find(task => task.key === stage.id)?.title;
  const taskLabel = stage && stageName && progress && progress.length > 1
    ? `${progress.indexOf(stage) + 1} / ${progress.length} · ${stageName}` : stageName;
  const showTaskStatuses = progress?.length === selected.length && progress?.every((item, i) => item.id === selected[i]);
  function updateDraft(ids: string[], order = orderedChoices.map(task => task.key)) {
    if (game) setDrafts(previous => ({ ...previous, [game.id]: { ids, order } }));
  }
  function start() {
    if (!game || !connection.snapshot?.device || selected.length === 0) return;
    updateDraft(selected);
    void job.start({ game_id: game.id, tasks: selected, expected_serial: connection.snapshot.device.serial }, launch => {
      setWatchedLaunch(launch);
      navigate('?' + new URLSearchParams({ app: game.id, launch }));
    });
  }
  function jump(section: string) {
    setNavOpen(false);
    requestAnimationFrame(() => {
      const panel = document.getElementById(section);
      panel?.focus({ preventScroll: true });
      panel?.scrollIntoView({ block: 'nearest', behavior: 'instant' });
    });
  }
  const snapshot = detail.data;
  const run = job.record?.status === 'failed' && snapshot && ['running', 'unconfirmed'].includes(snapshot.status)
    ? { ...snapshot, status: 'error', phase: '任务进程已退出', reason: job.record.message }
    : snapshot;
  const busyLabel = job.sending || (job.pending && !job.record) ? '正在启动…'
    : job.pending || run?.status === 'running' || liveId ? '任务执行中' : '';
  const started = run?.started_at && new Date(run.started_at);
  const remote = page?.id === 'mirror';
  const showWorkspace = !page || remote || chatting;
  const reviewRun = !page && (!!historyId || reviewLaunch);
  const reviewGameId = run?.game || appId || '';
  const reviewGame = games.find(item => item.id === reviewGameId);
  const recordedOnly = reviewRun && !(run?.status === 'running' && serial && run.serial === serial);
  const [visitedSerial, setVisitedSerial] = useState<string>();
  useEffect(() => {
    if (showWorkspace) setVisitedSerial(historicalChat || recordedOnly ? undefined : serial);
    else if (visitedSerial !== serial) setVisitedSerial(undefined);
  }, [showWorkspace, serial, visitedSerial, historicalChat, recordedOnly]);
  const selectedCapture = run && capture?.runId === run.id ? capture.target : null;
  function chooseCapture(target: CaptureTarget | null) {
    setCapture(run && target !== null ? { runId: run.id, target } : null);
  }
  const operation = connection.snapshot?.busy;
  return <MirrorPreferences serial={serial} busy={operation === 'chat' || operation === 'game'}>
  <div className="desk" data-compact={compact} data-menu={navOpen}>
    <div className="workspace-rail">
      <div className="rail-head">
        <div className="desk-brand"><i className="brand-glyph" aria-hidden="true"/><strong>Mobile Use</strong></div>
        <button className="menu-switch compact-switch" aria-label="切换导航栏" aria-controls="workspace-nav"
          aria-expanded={!compact} title={compact ? '展开导航栏' : '收起导航栏'} onClick={() => setCompact(!compact)}><SidebarSimple/></button>
        <button className="menu-switch mobile-switch" aria-label="切换导航栏" aria-controls="workspace-nav"
          aria-expanded={navOpen} title="切换导航栏" onClick={() => setNavOpen(!navOpen)}><SidebarSimple/></button>
      </div>
      <WorkspaceNav games={games} gameId={page ? undefined : reviewRun ? reviewGameId : game?.id} page={page?.id ?? null}
        onPage={choosePage} onApp={chooseApp}/>
    </div>
    <header className={page?.id === 'home' ? 'sr-only' : 'desk-bar'}>
      <h1 className="ui-page-title" id="workspace-title">{page?.name || (reviewRun ? '运行记录' : '应用自动化')}</h1>
      <div className="desk-state">
        {!page && run && started && Number.isFinite(started.getTime()) && <time className="run-stamp" dateTime={started.toISOString()}>
          {started.toLocaleString('zh-CN', {month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false,timeZone:'Asia/Shanghai'})}
        </time>}
        {historicalChat ? <span className="ai-record-device" title={chatSerial || undefined}>
          {chatSerial ? '记录设备 · ' + chatSerial : '设备未记录'}
        </span> : page?.id !== 'home' && <DeviceStatus snapshot={connection.snapshot}/>}
      </div>
    </header>
    {page?.id === 'home' && <HomePage connection={connection} onMirror={() => choosePage('mirror')}/>}
    <main className="desk-content" data-remote={remote} data-chat={chatting} hidden={!showWorkspace}
      aria-labelledby="workspace-title">
      <PhoneConversation key={JSON.stringify([chatSerial, turn])} visible={chatting} serial={chatSerial} turn={turn}
        connected={!!serial && serial === chatSerial} otherDevice={otherChatDevice} drafts={chatDrafts} onTarget={setChatTarget}
        onLiveTurn={setLiveChatTurn} onReturn={() => choosePage('chat')}/>
      <div className="setup-slot focus-section" id="task-config" tabIndex={-1} hidden={remote || chatting}>
        {reviewRun ? <section className="ui-card home-run-summary" aria-label="运行记录">
          <div className="setup-heading"><AppBadge gameId={reviewGameId}/>
            <h2>{reviewGame?.name || reviewGameId || '运行记录'}</h2></div>
          {run && <><h3>{run.goal || run.task_id || '运行记录'}</h3>
            <p>{run.serial ? '设备 · ' + run.serial : '设备未记录'}</p>
            {started && Number.isFinite(started.getTime()) && <p>开始于 {started.toLocaleString('zh-CN', {hour12: false, timeZone:'Asia/Shanghai'})}</p>}
          </>}
          {reviewGame && <button className="ui-button" onClick={() => navigate('?' + new URLSearchParams({ app: reviewGame.id }))}>返回任务配置</button>}
        </section> : game ? <TaskSetup key={game.id} game={game} tasks={orderedChoices} selected={selected}
          onSelect={ids => updateDraft(ids)} onReorder={order => updateDraft(selected, order)}
          onStart={start} busyLabel={busyLabel} deviceReady={!!serial} launchError={job.error} progress={showTaskStatuses ? progress : undefined}/>
          : <div className="ui-card blank-panel"><h2>任务配置</h2><div>{feed.error || (feed.data ? '暂无已配置的任务' : '正在加载任务…')}</div></div>}
      </div>
      <div className="observation-column">
        {!remote && !chatting && <div className="progress-slot focus-section" id="run-progress" tabIndex={-1}>
          {run && !detail.error ? <ExecutionProgress key={run.id} run={run} taskLabel={taskLabel}
            selected={typeof selectedCapture === 'number' ? selectedCapture : null} onChoose={chooseCapture}/>
            : <WaitingProgress loading={!feed.data || !!id} error={detail.error || feed.error}
              launchNote={launchId ? (job.pending ? (stageName ? `正在启动「${stageName}」…` : '正在启动任务…')
                : job.error || '本次启动未取得运行记录') : undefined}/>}
        </div>}
        <div className="focus-section device-slot" id="run-device" tabIndex={-1}>
          <DeviceScreen visible={showWorkspace} remote={remote} chat={chatting}
            serial={showWorkspace || visitedSerial === serial ? serial : undefined} checking={!connection.snapshot}
            onConnectHome={() => choosePage('home')}
            recordedOnly={recordedOnly} historicalChat={historicalChat} chatTarget={chatting ? chatTarget : null}
            run={detail.error ? null : run} selected={selectedCapture} onChoose={chooseCapture}/>
        </div>
      </div>
    </main>
  </div>
  </MirrorPreferences>;
}
