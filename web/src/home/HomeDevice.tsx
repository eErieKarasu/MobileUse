import { lazy, Suspense, useEffect, useRef, useState, type FormEvent } from 'react';
import { AndroidLogo, ArrowClockwise, ArrowLeft, BatteryCharging, BatteryMedium, CaretDown, Check, DeviceMobile, DotsThree, HardDrive, Plugs, PlugsConnected, Screencast, SlidersHorizontal, Usb, WifiHigh } from '@phosphor-icons/react';
import { transportNames, type DeviceAction, type Devices } from '../devices/useDevices';
import { useMirrorPreferences } from '../remote-mirror/MirrorPreferences';
import './home-device.css';

const ConnectionSettings = lazy(() => import('./ConnectionSettings'));
const gb = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 });
const phone = new URL('./assets/home-phone.webp', import.meta.url).href;
const tablet = new URL('./assets/home-tablet-duo.webp', import.meta.url).href;
type Panel = 'device' | 'usb' | 'pair' | 'connect';
const stateLabels: Record<string, string> = { unauthorized: '等待授权', offline: '已离线', recovery: '恢复模式', sideload: '侧载模式' };
const applicationNames: Record<string, string> = {
  'com.android.settings': '设置', 'com.android.systemui': '系统界面', 'com.android.launcher3': '桌面',
  'com.neowizgames.game.browndust2': '棕色尘埃 2',
};

export function HomeDevice({ connection, onMirror }: { connection: Devices; onMirror: () => void }) {
  const { snapshot, pending } = connection;
  const device = snapshot?.device;
  const { profile: { settings }, deferred, stored } = useMirrorPreferences();
  const [editing, setEditing] = useState<{ serial?: string } | null>(null);
  useEffect(() => {
    if (editing && editing.serial !== device?.serial) setEditing(null);
  }, [editing, device?.serial]);
  const [panel, setPanel] = useState<Panel>('device');
  const [address, setAddress] = useState('');
  const [code, setCode] = useState('');
  const [notice, setNotice] = useState('');
  const [problem, setProblem] = useState('');
  const heading = useRef<HTMLHeadingElement>(null);
  const usbButton = useRef<HTMLButtonElement>(null);
  const disconnectButton = useRef<HTMLButtonElement>(null);
  const wirelessButton = useRef<HTMLButtonElement>(null);
  const more = useRef<HTMLDetailsElement>(null);
  const moreButton = useRef<HTMLElement>(null);
  const origin = useRef<Panel | 'more'>('usb');
  useEffect(() => {
    function closeOutside(event: PointerEvent) {
      if (more.current?.open && !more.current.contains(event.target as Node)) more.current.open = false;
    }
    document.addEventListener('pointerdown', closeOutside);
    return () => document.removeEventListener('pointerdown', closeOutside);
  }, []);
  function open(next: Panel, trigger: Panel | 'more' = next) {
    if (panel === 'device') origin.current = trigger;
    setPanel(next); setNotice(''); setProblem(''); setCode(''); setAddress('');
    if (next !== 'device') requestAnimationFrame(() => heading.current?.focus());
    if (next === 'usb') void connection.refresh();
  }
  function close() {
    open('device');
    requestAnimationFrame(() => {
      const button = origin.current === 'more' ? moreButton.current : origin.current === 'pair' ? wirelessButton.current : usbButton.current;
      (button ?? heading.current)?.focus();
    });
  }
  async function apply(action: DeviceAction, body: object) {
    setNotice(''); setProblem('');
    try {
      const next = await connection.perform(action, body);
      if (action === 'disconnect') {
        requestAnimationFrame(() => usbButton.current?.focus());
        return;
      }
      // Pairing may succeed before ADB discovers the wireless connection port.
      if (action === 'pair') {
        setCode(''); setAddress('');
        if (!next.pairConnected) {
          setPanel('connect'); setNotice('配对成功。请输入手机无线调试首页的连接地址。'); return;
        }
      }
      if (next.status === 'multiple') { setPanel('usb'); setNotice('请选择本次使用的设备。'); return; }
      close();
    } catch (error) {
      setProblem(error instanceof Error && error.name !== 'TimeoutError' ? error.message : '请求超时，请检查设备连接后重试。');
      if (action === 'disconnect') requestAnimationFrame(() => disconnectButton.current?.focus());
    }
  }
  function submit(event: FormEvent) {
    event.preventDefault();
    if (pending) return;
    if (panel === 'pair') void apply('pair', { address: address.trim(), code });
    else void apply('connect', { address: address.trim() });
  }
  const title = device?.name || device?.serial || '连接设备';
  const subtitle = !snapshot ? '正在检测设备…' : snapshot.status === 'unauthorized' ? '请在手机上允许 USB 调试'
    : snapshot.status === 'multiple' ? '检测到多台设备，请选择一台' : snapshot.status === 'unknown' ? '设备状态未知'
    : snapshot.detached ? '已断开工作台连接' : snapshot.serial ? '上次使用的设备已离线' : '尚未连接设备';
  const busy = snapshot?.busy;
  const disconnectHint = busy ? '设备正在使用中，结束当前操作后可断开工作台连接。' : '从当前工作台断开，可在设备列表中重新连接。';
  const settingsButton = <button className="ui-button" disabled={pending} aria-haspopup="dialog"
    onClick={() => setEditing({ serial: device?.serial })}><SlidersHorizontal/>连接设置</button>;
  const panelTitle = panel === 'usb' ? '选择设备' : panel === 'pair' ? '无线配对' : '连接已配对设备';
  return <section className="ui-card home-device" data-editing={panel !== 'device'} aria-label="设备连接">
    {panel === 'device' ? <div className="device-hero">
      <div className="device-hero-copy">
        <header className="home-device-head">
          <h2 ref={heading} tabIndex={-1}>
            {device ? <button ref={usbButton} className="home-picker" disabled={pending} onClick={() => open('usb')} title={title} aria-label={'选择设备，当前为 ' + title}>
              <bdi>{title}</bdi><CaretDown aria-hidden="true"/></button> : title}
          </h2>
          <p className="home-link-state"><i data-online={!!device}/>{device ? '已连接 · ' + transportNames[device.transport] : subtitle}</p>
        </header>
        {device && (device.androidVersion || device.battery != null || device.storage) && <dl className="device-hero-specs">
          {device.androidVersion && <div><dt className="sr-only">操作系统</dt><dd><AndroidLogo/>Android {device.androidVersion}</dd></div>}
          {device.battery != null && <div><dt className="sr-only">电池</dt><dd>
            {device.charging ? <BatteryCharging/> : <BatteryMedium/>}{device.battery}%{device.charging ? ' · 充电中' : ''}</dd></div>}
          {device.storage && <div title="数据分区 · 已用 / 总容量"><dt className="sr-only">数据分区已用 / 总容量</dt><dd>
            <HardDrive/>{gb.format(device.storage.usedBytes / 1e9)} GB / {gb.format(device.storage.totalBytes / 1e9)} GB</dd></div>}
        </dl>}
        <p className="home-mirror-summary" aria-label="镜像偏好">
          <span>{settings.maxSize ? settings.maxSize + ' px' : '原始分辨率'}</span>
          <span>{settings.maxFps ? settings.maxFps + ' FPS' : '帧率不限'}</span>
          <span>{settings.bitRate} Mbps</span>
          <span>{settings.audio ? '声音开启' : '声音关闭'}</span>
          <span>{settings.keepActive ? '保持唤醒' : '自动休眠'}</span>
          {settings.wakeOnConnect && <span>连接时唤醒</span>}
        </p>
        {deferred && <p className="home-connection-notice" role="status">新设置将在下次连接画面时生效。</p>}
        {!stored && <p className="home-connection-error" role="status">浏览器无法保存偏好，本次设置仍可使用。</p>}
        {(problem || connection.error) && <p className="home-connection-error" role="alert">{problem || connection.error}</p>}
        <div className="home-connect-actions">
          {device ? <>
            <button className="ui-button ui-primary" disabled={pending} onClick={onMirror}><Screencast/>查看画面</button>
            {settingsButton}
            <details ref={more} inert={pending} className="device-hero-more" onKeyDown={event => {
              if (event.key === 'Escape') {
                event.currentTarget.open = false; moreButton.current?.focus();
              }
            }} onBlur={event => {
              if (!event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false;
            }}>
              <summary ref={moreButton} className="ui-button" aria-label="更多设备操作" title="更多设备操作"><DotsThree weight="bold"/></summary>
              <div className="device-hero-menu">
                {(device.foreground || busy) && <p title={device.foreground}>
                  {[device.foreground && '前台 · ' + (applicationNames[device.foreground] || device.foreground),
                    busy === 'chat' ? 'AI 操作中' : busy === 'game' ? '自动化执行中' : busy === 'mirror' ? '镜像控制中' : ''].filter(Boolean).join(' · ')}
                </p>}
                <button onClick={() => open('usb', 'more')}><PlugsConnected/>管理连接</button>
                <button onClick={() => {
                  if (more.current) more.current.open = false;
                  moreButton.current?.focus();
                  void connection.refresh();
                }}><ArrowClockwise/>重新检测</button>
                <button ref={disconnectButton} disabled={!!busy || pending}
                  title={disconnectHint} aria-description={disconnectHint} onClick={() => void apply('disconnect', { serial: device.serial })}>
                  <Plugs/>{pending ? '正在断开…' : '断开连接'}</button>
              </div>
            </details>
          </> : <>
            <button ref={usbButton} className="ui-button" onClick={() => open('usb')}><Usb/>{snapshot?.detached ? '重新连接' : snapshot?.status === 'multiple' ? '选择设备' : 'USB 连接'}</button>
            <button ref={wirelessButton} className="ui-button" onClick={() => open('pair')}><WifiHigh/>无线连接</button>
            {settingsButton}
          </>}
        </div>
      </div>
      <div className="home-device-art" data-kind={device?.kind || 'tablet'} aria-hidden="true">
        <img src={device?.kind === 'phone' ? phone : tablet} alt="" draggable={false}/>
      </div>
    </div> : <div className="home-connection-panel" onKeyDown={event => { if (event.key === 'Escape' && !pending) close(); }}>
      <button type="button" className="home-back" disabled={pending} onClick={close}><ArrowLeft size={18}/>返回</button>
      <h2 ref={heading} tabIndex={-1}>{panelTitle}</h2>
      {panel === 'usb' ? <>
        <p>{snapshot?.detached && snapshot.devices.length ? '请选择要重新连接到工作台的设备。' : '用数据线连接手机，开启 USB 调试，并在手机上允许此电脑调试。'}</p>
        <ul className="home-device-list" aria-label="检测到的设备">
          {(snapshot?.devices || []).map(item => <li key={item.serial}>
            <button disabled={pending || item.state !== 'device'} onClick={() => void apply('select', { serial: item.serial })}>
              <DeviceMobile size={20}/><span><strong>{item.name || item.serial}</strong>
                <small>{[transportNames[item.transport], item.name && item.name !== item.serial ? item.serial : '', item.state !== 'device' ? stateLabels[item.state] || item.state : ''].filter(Boolean).join(' · ')}</small>
              </span>{item.serial === device?.serial && <Check size={18} aria-label="当前设备"/>}
            </button>
          </li>)}
        </ul>
        {!snapshot?.devices.length && <div className="home-wait-device"><PlugsConnected size={20}/>{connection.error || '等待设备接入…'}</div>}
        <div className="home-connection-links"><button disabled={pending} onClick={() => void connection.refresh()}><ArrowClockwise size={18}/>重新检测</button>
          <button disabled={pending} onClick={() => open('pair')}><WifiHigh size={18}/>使用无线连接</button></div>
      </> : <>
        <p>{panel === 'pair' ? '在手机的「开发者选项 → 无线调试」中点按「使用配对码配对设备」，输入显示的地址和六位配对码。' : '在手机的「无线调试」首页查看 IP 地址和端口。手机与电脑须连接同一网络。'}</p>
        <form onSubmit={submit}>
          <label>{panel === 'pair' ? '配对地址' : '连接地址'}<input className="ui-field" required disabled={pending} value={address}
            placeholder="192.168.1.2:37000" autoComplete="off" autoCapitalize="none" spellCheck={false}
            onChange={event => setAddress(event.target.value)}/></label>
          {panel === 'pair' && <label>六位配对码<input className="ui-field" required disabled={pending} inputMode="numeric" pattern="[0-9]{6}" maxLength={6}
            value={code} autoComplete="off" placeholder="000000" onChange={event => setCode(event.target.value.replace(/[^0-9]/g, ''))}/></label>}
          <button className="ui-button" disabled={pending || !address.trim() || panel === 'pair' && code.length !== 6}>
            {pending ? '正在处理…' : panel === 'pair' ? '配对设备' : '连接设备'}</button>
        </form>
        <div className="home-connection-links"><button disabled={pending} onClick={() => open(panel === 'pair' ? 'connect' : 'pair')}>
          {panel === 'pair' ? '已配对？直接连接' : '使用配对码配对'}</button></div>
      </>}
      {notice && <p className="home-connection-notice" role="status">{notice}</p>}
      {problem && <p className="home-connection-error" role="alert">{problem}</p>}
    </div>}
    {editing && editing.serial === device?.serial &&
      <Suspense fallback={<span className="sr-only" role="status">正在加载连接设置</span>}>
        <ConnectionSettings deviceName={device?.name} onClose={() => setEditing(null)}/>
      </Suspense>}
  </section>;
}
