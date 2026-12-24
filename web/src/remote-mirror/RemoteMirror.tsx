import { useCallback, useLayoutEffect, useRef, useState, type PointerEvent, type ReactNode, type RefObject } from 'react';
import { CornersIn, CornersOut, DeviceMobile, Plugs, Screencast } from '@phosphor-icons/react';
import { ApiError, read } from '../shared/api';
import type { DeviceSnapshot } from '../devices/useDevices';
import { mirrorControlLease, mirrorPath, openMirrorSession, postMirror, type MirrorSession } from './api';
import { playSessionAudio, preparePreviewAudio } from './mirrorSessionAudio';
import { inputQueue, screenPoint, type DeviceCommand, type MirrorInput, type ScreenPoint } from './mirrorInput';
import { MirrorToolbar } from './MirrorToolbar';
import { useMirrorPreferences } from './MirrorPreferences';
import { mirrorOptions, type MirrorSettings, type VideoKey } from './mirrorSettings';
import { MirrorFrameMeter } from './mirrorMetrics';
import { useMirrorView } from './useMirrorView';
import './remote-mirror.css';

type Connection = {
  abort: AbortController;
  acquireControl?: ReturnType<typeof mirrorControlLease>;
  serial?: string;
  input?: (event: MirrorInput) => void;
  touch?: { pointerId: number; point: ScreenPoint };
  rebootSent?: boolean;
};

function cancelTouch(connection: Connection | null) {
  if (!connection?.touch) return;
  connection.input?.({ action: 'cancel', ...connection.touch.point });
  connection.touch = undefined;
}

export type MirrorFrame = {
  canvas: RefObject<HTMLCanvasElement | null>;
  onDraw: RefObject<(() => void) | null>;
  serial: string;
};

type MirrorProps = {
  view: 'control' | 'preview' | 'embedded';
  visible: boolean;
  serial: string;
  renderOverlay?: (frame: MirrorFrame) => ReactNode;
};

export function PreviewHeading({ children, mode }: { children?: ReactNode; mode: string }) {
  return <header className="ai-pane-header">
    <h2 id="chat-device-title"><Screencast aria-hidden="true"/>设备画面</h2>
    <span className="ai-screen-mode">{mode}</span>
    {children}
  </header>;
}

export function RemoteMirror({ view, visible, serial, renderOverlay }: MirrorProps) {
  const { stage, canvas, layout, preparePlayer } = useMirrorView();
  const panel = useRef<HTMLElement>(null);
  const remote = view === 'control';
  const preview = view === 'preview';
  const onFrameDrawn = useRef<(() => void) | null>(null);
  const [fullscreen, setFullscreen] = useState(false);
  const active = useRef<Connection | null>(null);
  const restorePlayback = useRef(false);
  const [controlling, setControlling] = useState(false);
  const { profile, save, setActive, deferred, stored } = useMirrorPreferences();
  const { settings } = profile;
  const latest = useRef(settings);
  useLayoutEffect(() => { latest.current = settings; }, [settings]);
  const [connecting, setConnecting] = useState(false);
  const [session, setSession] = useState<(MirrorSession & { meter: MirrorFrameMeter }) | null>(null);
  const [size, setSize] = useState('');
  const [error, setError] = useState('');
  const [inputNotice, setInputNotice] = useState('');
  const [audioNotice, setAudioNotice] = useState('');
  const [needsGesture, setNeedsGesture] = useState(false);
  const [unlockAudio, setUnlockAudio] = useState<(() => void) | null>(null);
  const [rebooting, setRebooting] = useState(false);
  const canControl = remote && visible && controlling;
  const canTouch = canControl && !connecting && !!size && !rebooting;

  const disconnect = useCallback(({ message = '', notice = '', keepFrame = false }: {
    message?: string; notice?: string; keepFrame?: boolean;
  } = {}) => {
    const previous = active.current;
    active.current = null;
    setActive(null);
    previous?.abort.abort();
    setConnecting(false);
    setControlling(false);
    setSession(null);
    if (!keepFrame) setSize('');
    setError(message);
    setInputNotice(notice);
    setAudioNotice('');
    setNeedsGesture(false);
    setUnlockAudio(null);
    setRebooting(false);
  }, [setActive]);

  async function toggleFullscreen() {
    const element = panel.current;
    if (!element) return;
    setInputNotice('');
    try {
      if (document.fullscreenElement === element) await document.exitFullscreen();
      else await element.requestFullscreen();
    } catch {
      setInputNotice('全屏切换失败，请检查浏览器的全屏权限后重试。');
    }
  }

  const connect = useCallback(async function connect(options: MirrorSettings = latest.current) {
    const expectedSerial = serial;
    disconnect({ keepFrame: true });
    const connection: Connection = { abort: new AbortController(), serial: expectedSerial };
    active.current = connection;
    const signal = connection.abort.signal;
    // A task may have started since the last device poll. Keep its preview alive
    // if the device is busy or if we cannot confirm the current selection.
    const reconnect = async (next: MirrorSettings) => {
      const device = await read<DeviceSnapshot>('/api/devices', AbortSignal.any([signal, AbortSignal.timeout(5000)]))
        .catch(() => null);
      if (signal.aborted || latest.current !== next || device?.device?.serial !== expectedSerial
        || device.busy === 'chat' || device.busy === 'game') return;
      void connect(next);
    };
    setActive({ settings: options, reconnect });
    const fail = (reason: unknown) => {
      if (active.current !== connection) return;
      disconnect({ message: reason instanceof Error ? reason.message : '镜像连接已中断。' });
    };
    setConnecting(true);
    try {
      const { play } = preparePlayer();
      let audio: ReturnType<typeof preparePreviewAudio> | undefined;
      if (options.audio) {
        try {
          audio = preparePreviewAudio(signal, setNeedsGesture);
          const { unlock } = audio;
          setUnlockAudio(() => unlock);
        } catch {
          setAudioNotice('浏览器无法播放设备声音。');
        }
      }
      const opened = await openMirrorSession(mirrorOptions(options, expectedSerial, !!audio), signal);
      if (signal.aborted) return;
      const path = mirrorPath(opened);
      connection.serial = opened.serial;
      if (opened.control) throw new Error('设备未能建立只读镜像连接。');
      connection.acquireControl = mirrorControlLease(path, signal, message => fail(new Error(message)));
      const meter = new MirrorFrameMeter();
      setSession({ ...opened, meter });
      if (audio) {
        if (!opened.audio) setUnlockAudio(null);
        void playSessionAudio(opened, audio.context, signal, setAudioNotice);
      }
      await play(path, signal, {
        onResize(size) {
          cancelTouch(connection);
          setSize(size);
          setConnecting(false);
        },
        onDraw: (receivedAt, drawnAt) => {
          meter.drawn(receivedAt, drawnAt);
          onFrameDrawn.current?.();
        },
        onError: message => { if (!connection.rebootSent) fail(new Error(message)); },
      });
    } catch (reason) {
      // The video socket can close before the reboot request receives its HTTP receipt.
      if (!connection.rebootSent) fail(reason);
    }
  }, [disconnect, preparePlayer, serial, setActive]);

  useLayoutEffect(() => {
    if (!needsGesture || !unlockAudio) return;
    // A navigation click also unlocks playback when its destination hides the viewer.
    const activate = (event: Event) => { if (event.isTrusted) unlockAudio(); };
    document.addEventListener('click', activate, true);
    return () => document.removeEventListener('click', activate, true);
  }, [needsGesture, unlockAudio]);

  useLayoutEffect(() => { if (visible) layout(); }, [layout, view, fullscreen, visible]);

  useLayoutEffect(() => {
    const connection = active.current;
    if (!remote || !visible) {
      setInputNotice('');
      if ((!preview || !visible) && panel.current && document.fullscreenElement === panel.current) {
        void document.exitFullscreen().catch(() => {});
      }
      return;
    }
    const acquireControl = connection?.acquireControl;
    if (!session || !connection || !acquireControl) return;
    setInputNotice('');
    const input = new AbortController();
    const media = connection.abort.signal;
    const signal = AbortSignal.any([media, input.signal]);
    const path = mirrorPath(session);
    const acquire = async () => {
      const token = await acquireControl(signal);
      if (signal.aborted) return;
      if (token === null) { setInputNotice('设备控制权已被占用，当前仅观看。'); return; }
      const send = async (event: MirrorInput) => {
        if (signal.aborted) return;
        const reboot = event.action === 'reboot';
        if (reboot) connection.rebootSent = true;
        try {
          await postMirror(path + '/input', { ...event, control_token: token }, { signal: reboot ? media : signal });
        } catch (reason) {
          if (reboot && !media.aborted) {
            disconnect({ message: reason instanceof Error ? reason.message : '未能确认设备是否收到重启请求。' });
          }
          throw reason;
        }
        if (reboot && !media.aborted) disconnect({ notice: '已请求重启设备，设备启动后可重连画面。' });
      };
      const stopControl = (reason: unknown) => {
        if (signal.aborted) return;
        input.abort();
        connection.input = undefined;
        connection.touch = undefined;
        setControlling(false);
        setRebooting(false);
        setInputNotice(reason instanceof Error ? reason.message : '设备控制连接中断，当前仅观看。');
      };
      const inputError = (reason: unknown) => {
        if (!(reason instanceof ApiError) || reason.status !== 409) { stopControl(reason); return; }
        // Discard the drag after rotation before accepting coordinates in the new orientation.
        const surface = canvas.current;
        if (!surface) { stopControl(reason); return; }
        connection.touch = undefined;
        connection.input = undefined;
        setInputNotice(reason.message);
        void send({ action: 'cancel', x: 0, y: 0, width: surface.width, height: surface.height })
          .then(() => { if (!signal.aborted) connection.input = inputQueue(send, inputError, signal); })
          .catch(stopControl);
      };
      connection.input = inputQueue(send, inputError, signal);
      setControlling(true);
    };
    void acquire().catch(reason => {
      if (!signal.aborted) setInputNotice(reason instanceof Error ? reason.message : '暂时无法取得设备控制权。');
    });
    return () => {
      input.abort();
      connection.input = undefined;
      connection.touch = undefined;
      setControlling(false);
      setRebooting(false);
    };
  }, [remote, preview, visible, session, canvas, disconnect]);

  useLayoutEffect(() => {
    void connect();
    const leave = () => {
      restorePlayback.current = !!active.current;
      disconnect();
    };
    const restore = (event: PageTransitionEvent) => {
      if (event.persisted && restorePlayback.current) void connect();
    };
    const stopTouch = () => cancelTouch(active.current);
    const syncFullscreen = () => {
      stopTouch();
      setFullscreen(!!panel.current && document.fullscreenElement === panel.current);
    };
    document.addEventListener('fullscreenchange', syncFullscreen);
    window.addEventListener('pagehide', leave);
    window.addEventListener('pageshow', restore);
    window.addEventListener('blur', stopTouch);
    return () => {
      document.removeEventListener('fullscreenchange', syncFullscreen);
      window.removeEventListener('pagehide', leave);
      window.removeEventListener('pageshow', restore);
      window.removeEventListener('blur', stopTouch);
      disconnect();
    };
  }, [connect, disconnect]);

  function changeLimit(key: VideoKey, value: number) {
    if (value !== settings[key]) save({ ...profile, settings: { ...settings, [key]: value } });
  }

  function touch(event: PointerEvent<HTMLCanvasElement>, action: 'down' | 'move' | 'up') {
    if (!canTouch) return;
    const connection = active.current;
    if (!connection?.input) return;
    const surface = event.currentTarget;
    if (action === 'down') {
      if (event.button !== 0 || !event.isPrimary || connection.touch) return;
      setInputNotice('');
      surface.setPointerCapture(event.pointerId);
    } else if (connection.touch?.pointerId !== event.pointerId) return;
    event.preventDefault();
    const point = screenPoint(surface, event.clientX, event.clientY);
    connection.touch = { pointerId: event.pointerId, point };
    connection.input({ action, ...point });
    if (action === 'up') connection.touch = undefined;
  }

  function cancelPointer(event: PointerEvent<HTMLCanvasElement>) {
    if (active.current?.touch?.pointerId === event.pointerId) cancelTouch(active.current);
  }

  function command(action: DeviceCommand) {
    const connection = active.current;
    if (!canControl || !connection?.input || (action !== 'wake' && (connecting || !size)) || rebooting) return;
    cancelTouch(connection);
    setInputNotice('');
    if (action === 'reboot') setRebooting(true);
    connection.input({ action });
  }

  function screenshot() {
    const connection = active.current;
    if (!size || !connection) return;
    canvas.current?.toBlob(blob => {
      if (active.current !== connection) return;
      if (!blob) { setInputNotice('无法生成截图，请重试。'); return; }
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = 'MobileUse-' + new Date().toISOString().replace(/[:.]/g, '-') + '.png';
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      setInputNotice('已生成 PNG 截图。');
    }, 'image/png');
  }

  const liveSize = connecting || !session ? '' : size;
  const reconnect = () => void connect();
  const statusMessage = rebooting ? '正在请求重启设备…' : connecting && size ? '正在重连画面，显示上一帧。'
    : inputNotice || (!stored && '浏览器无法保存偏好，本次设置仍可使用。')
      || (deferred && '设置将在下次连接画面时生效。') || (remote && session && !canControl ? '仅观看' : '');
  const waiting = !session ? '正在连接画面' : session.wake_skipped
    ? '设备正在使用，已跳过唤醒。等待设备画面' : '等待设备画面';
  const connectionAction = remote && (connecting || !session) && <button type="button" className="ui-button ui-on-canvas"
    onClick={connecting ? () => disconnect() : reconnect}>
    <Plugs/>{connecting ? '取消连接画面' : error ? '重连画面' : '连接画面'}
  </button>;
  return <section ref={panel} hidden={!visible} className={remote ? 'ui-card mirror-panel' : preview ? 'ui-card ai-device-player' : 'device-mirror-player'}
    aria-labelledby={remote ? 'workspace-title' : preview ? 'chat-device-title' : undefined}>
    {preview && <PreviewHeading mode={liveSize ? '实时 · 只读' : '只读'}>
      {document.fullscreenEnabled && <button type="button" onClick={toggleFullscreen}
        aria-label={fullscreen ? '退出全屏' : '全屏查看设备画面'} title={fullscreen ? '退出全屏' : '全屏查看设备画面'}>
        {fullscreen ? <CornersIn size={18}/> : <CornersOut size={18}/>}
      </button>}
    </PreviewHeading>}
    <div className="mirror-display">
      <div className={remote || preview ? 'mirror-stage' : 'mirror-stage live-device-screen'} ref={stage}>
        <div className="mirror-viewport" data-playing={Boolean(size)}>
          <canvas ref={canvas} hidden={!size} className={canTouch ? 'can-touch' : undefined}
            aria-label={remote ? '设备实时画面' : '只读设备实时画面'}
            onPointerDown={canTouch ? event => touch(event, 'down') : undefined}
            onPointerMove={canTouch ? event => touch(event, 'move') : undefined}
            onPointerUp={canTouch ? event => touch(event, 'up') : undefined}
            onPointerCancel={canTouch ? cancelPointer : undefined} onLostPointerCapture={canTouch ? cancelPointer : undefined}
            onContextMenu={canTouch ? event => event.preventDefault() : undefined}/>
          {visible && liveSize && session && renderOverlay?.({ canvas, onDraw: onFrameDrawn, serial: session.serial })}
          {!size && <div className="mirror-empty" role={error ? 'alert' : 'status'}>
            <span className="mirror-empty-glyph" data-connecting={connecting}><DeviceMobile size={28} aria-hidden="true"/></span>
            <p>{error || inputNotice || (connecting ? waiting : '镜像已断开')}</p>
            {connectionAction}
            {!remote && error && <button type="button" className="ui-button ui-on-canvas" onClick={reconnect}>重连画面</button>}
          </div>}
        </div>
        {size && connectionAction && <div className="mirror-reconnect">{connectionAction}</div>}
      </div>
      {remote && <MirrorToolbar sessionId={session?.id} size={liveSize} control={canControl} meter={session?.meter}
        settings={settings} onChangeLimit={changeLimit} rebooting={rebooting} fullscreen={fullscreen}
        onFullscreen={toggleFullscreen}
        onScreenshot={screenshot} onCommand={command} onDisconnect={() => disconnect()}/>}
    </div>
    {size && statusMessage && <p className="mirror-notice" role="status">{statusMessage}</p>}
    {!error && audioNotice && <div className="live-audio-notice">
      <span role="status">{audioNotice}</span>
      <button type="button" className="ui-button" onClick={reconnect}>重连画面</button>
    </div>}
  </section>;
}
