import { useEffect, useRef, useState, type ReactNode } from 'react';
import {
  ArrowUUpLeft, Camera, Cards, CornersIn, CornersOut, DeviceRotate, DotsThree, House,
  Plugs, Power, SlidersHorizontal, Sun, type Icon,
} from '@phosphor-icons/react';
import { MirrorDisplaySettings } from './MirrorDisplaySettings';
import type { DeviceCommand } from './mirrorInput';
import type { FrameSample, MirrorFrameMeter } from './mirrorMetrics';
import type { MirrorSettings } from './mirrorSettings';

type Props = {
  sessionId?: string;
  size: string;
  meter?: MirrorFrameMeter;
  settings: MirrorSettings;
  onChangeLimit: (key: keyof MirrorSettings, value: number) => void;
  control: boolean;
  rebooting: boolean;
  fullscreen: boolean;
  onFullscreen: () => void;
  onScreenshot: () => void;
  onCommand: (command: DeviceCommand) => void;
  onDisconnect: () => void;
};

function Tool({ label, icon: Glyph, onClick, disabled, title = label, expanded, controls }: {
  label: string; icon: Icon; onClick: () => void; disabled?: boolean; title?: string;
  expanded?: boolean; controls?: string;
}) {
  return <button type="button" className="mirror-tool" onClick={onClick} disabled={disabled}
    title={title} aria-expanded={expanded} aria-controls={expanded ? controls : undefined}>
    <Glyph size={19} aria-hidden="true"/><span>{label}</span>
  </button>;
}

function ToolbarDock({ fullscreen, menuOpen, children }: { fullscreen: boolean; menuOpen: boolean; children: ReactNode }) {
  const [revealed, setRevealed] = useState(false);
  const dock = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setRevealed(false);
    const panel = document.fullscreenElement;
    if (!fullscreen || !(panel instanceof HTMLElement)) return;

    let hovering = false;
    let hideTimer: number | undefined;
    function updateHover(next: boolean) {
      if (next === hovering) return;
      hovering = next;
      window.clearTimeout(hideTimer);
      if (next) setRevealed(true);
      else hideTimer = window.setTimeout(() => setRevealed(false), 450);
    }
    function move(event: PointerEvent) {
      if (event.pointerType !== 'mouse' || event.buttons) return;
      const overTools = event.target instanceof Node && dock.current?.contains(event.target);
      updateHover(event.clientY >= window.innerHeight - 12 || !!overTools);
    }
    function leave(event: PointerEvent) {
      if (event.pointerType === 'mouse') updateHover(false);
    }
    panel.addEventListener('pointermove', move);
    panel.addEventListener('pointerleave', leave);
    return () => {
      panel.removeEventListener('pointermove', move);
      panel.removeEventListener('pointerleave', leave);
      window.clearTimeout(hideTimer);
    };
  }, [fullscreen]);

  const visible = !fullscreen || revealed || menuOpen;
  return <div ref={dock} className="mirror-toolbar-dock" data-revealed={visible} inert={!visible}>
    <div className="mirror-tools" role="group" aria-label="设备操作工具栏">{children}</div>
  </div>;
}

function MirrorReadout({ size, meter }: { size: string; meter?: MirrorFrameMeter }) {
  const [reading, setReading] = useState<{ source: MirrorFrameMeter; sample: FrameSample | null } | null>(null);
  useEffect(() => {
    if (!meter) return;
    const timer = window.setInterval(() => setReading({ source: meter, sample: meter.sample(performance.now()) }), 1000);
    return () => window.clearInterval(timer);
  }, [meter]);
  const sample = reading && reading.source === meter ? reading.sample : null;

  return <dl className="mirror-metrics" aria-label="镜像实时数据" data-playing={Boolean(size)}>
    {size && <div><dt>实际画面</dt><dd>{size} · {sample ? Math.round(sample.fps) : '—'} FPS</dd></div>}
    <div title="浏览器读到完整视频帧至提交画布绘制的平均耗时">
      <dt>显示延迟</dt><dd>{sample?.latencyMs != null ? sample.latencyMs.toFixed(1) + ' ms' : '—'}</dd>
    </div>
  </dl>;
}

export function MirrorToolbar(props: Props) {
  const [openMenu, setOpenMenu] = useState<'settings' | 'more' | null>(null);
  const menu = useRef<HTMLDivElement>(null);
  const confirmReboot = useRef<HTMLDialogElement>(null);
  const ready = Boolean(props.size);
  const control = props.control && ready && !props.rebooting;

  useEffect(() => {
    // Connection actions belong to one session. Display settings survive a quality change and reconnect.
    setOpenMenu(current => current === 'more' ? null : current);
  }, [props.sessionId]);

  useEffect(() => {
    if (!openMenu) return;
    function outside(event: globalThis.PointerEvent) {
      if (!(event.target instanceof Node) || menu.current?.contains(event.target)) return;
      // Dismissing the menu on the live image must not start an Android tap.
      if (event.target instanceof HTMLCanvasElement && event.target.matches('.mirror-viewport canvas')) {
        event.preventDefault();
        event.stopPropagation();
      }
      setOpenMenu(null);
    }
    function focusOutside(event: FocusEvent) {
      if (event.target instanceof Node && !menu.current?.contains(event.target)) setOpenMenu(null);
    }
    function escape(event: KeyboardEvent) {
      if (event.key === 'Escape') {
        menu.current?.querySelector('button')?.focus();
        setOpenMenu(null);
      }
    }
    document.addEventListener('pointerdown', outside, true);
    document.addEventListener('focusin', focusOutside);
    document.addEventListener('keydown', escape);
    return () => {
      document.removeEventListener('pointerdown', outside, true);
      document.removeEventListener('focusin', focusOutside);
      document.removeEventListener('keydown', escape);
    };
  }, [openMenu]);

  return <>
    <ToolbarDock fullscreen={props.fullscreen} menuOpen={openMenu !== null}>
      <div className="mirror-tool-group mirror-nav-group" role="group" aria-label="系统导航">
        <Tool label="返回" icon={ArrowUUpLeft} title="Android 返回键" disabled={!control} onClick={() => props.onCommand('back')}/>
        <Tool label="主页" icon={House} title="Android 主屏幕" disabled={!control} onClick={() => props.onCommand('home')}/>
        <Tool label="多任务" icon={Cards} title="最近使用的应用" disabled={!control} onClick={() => props.onCommand('recents')}/>
      </div>
      <div className="mirror-tool-group mirror-device-group" role="group" aria-label="设备操作">
        <Tool label="唤醒" icon={Sun} title="点亮设备屏幕" disabled={!props.control || props.rebooting}
          onClick={() => props.onCommand('wake')}/>
        <Tool label="截图" icon={Camera} title="保存当前设备画面为 PNG" disabled={!ready} onClick={props.onScreenshot}/>
        <Tool label="旋转" icon={DeviceRotate} title="切换设备横竖屏" disabled={!control} onClick={() => props.onCommand('rotate')}/>
      </div>
      <MirrorReadout size={props.size} meter={ready ? props.meter : undefined}/>
      <div className="mirror-tool-group mirror-view-group" role="group" aria-label="画面与连接">
        <Tool label={props.fullscreen ? '退出全屏' : '全屏'} icon={props.fullscreen ? CornersIn : CornersOut}
          title={props.fullscreen ? '退出全屏（Esc）' : document.fullscreenEnabled ? '全屏显示远程镜像' : '当前页面无法使用浏览器全屏'}
          disabled={!props.fullscreen && !document.fullscreenEnabled} onClick={props.onFullscreen}/>
        <div className="mirror-popover-anchor" ref={openMenu === 'settings' ? menu : undefined}>
          <Tool label="画面设置" icon={SlidersHorizontal} expanded={openMenu === 'settings'} controls="mirror-display-settings"
            disabled={props.rebooting} onClick={() => setOpenMenu(openMenu === 'settings' ? null : 'settings')}/>
          {openMenu === 'settings' && <MirrorDisplaySettings settings={props.settings} onChange={props.onChangeLimit}
            disabled={props.rebooting}/>}
        </div>
        <div className="mirror-popover-anchor" ref={openMenu === 'more' ? menu : undefined}>
          <Tool label="更多" icon={DotsThree} expanded={openMenu === 'more'} controls="mirror-more-actions"
            disabled={!props.sessionId || props.rebooting} onClick={() => setOpenMenu(openMenu === 'more' ? null : 'more')}/>
          {openMenu === 'more' && <div className="mirror-menu" id="mirror-more-actions">
            <button disabled={!control} onClick={() => {
              setOpenMenu(null);
              confirmReboot.current?.showModal();
            }}><Power/>重启设备</button>
            <button onClick={props.onDisconnect}><Plugs/>断开镜像</button>
          </div>}
        </div>
      </div>
    </ToolbarDock>
    <dialog key={props.sessionId} className="mirror-confirm" ref={confirmReboot} aria-labelledby="mirror-confirm-title"
      aria-describedby="mirror-confirm-text">
      <h2 id="mirror-confirm-title">重启设备？</h2>
      <p id="mirror-confirm-text">设备上的应用将关闭，镜像连接也会结束。</p>
      <form method="dialog">
        <button className="ui-button" autoFocus>取消</button>
        <button className="ui-button mirror-danger" onClick={() => props.onCommand('reboot')}>确认重启</button>
      </form>
    </dialog>
  </>;
}
