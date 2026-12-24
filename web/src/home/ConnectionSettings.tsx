import { useLayoutEffect, useRef, useState } from 'react';
import { ArrowCounterClockwise, X } from '@phosphor-icons/react';
import { VideoSettings } from '../remote-mirror/MirrorDisplaySettings';
import { useMirrorPreferences } from '../remote-mirror/MirrorPreferences';
import { defaults, presetName, presets } from '../remote-mirror/mirrorSettings';
import './connection-settings.css';

function Switch({ title, description, checked, onChange }: {
  title: string; description: string; checked: boolean; onChange: (checked: boolean) => void;
}) {
  return <label className="connection-switch">
    <span>{title}<small>{description}</small></span>
    <input type="checkbox" role="switch" aria-label={title} checked={checked}
      onChange={event => onChange(event.currentTarget.checked)}/>
  </label>;
}

export default function ConnectionSettings({ deviceName, onClose }: { deviceName?: string; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const { serial, profile, applyMode, save } = useMirrorPreferences();
  const [settings, setSettings] = useState(profile.settings);
  const [remember, setRemember] = useState(profile.remember);
  const preset = presetName(settings);
  const mode = applyMode(settings);

  useLayoutEffect(() => {
    const panel = dialog.current!;
    panel.showModal();
    return () => panel.close();
  }, []);

  return <dialog className="connection-drawer" ref={dialog} aria-labelledby="connection-title"
    onCancel={onClose} onClick={event => { if (event.target === event.currentTarget) onClose(); }}>
    <form onSubmit={event => { event.preventDefault(); save({ settings, remember }); onClose(); }}>
      <header>
        <div><h2 id="connection-title">连接设置</h2>
          <small>{serial ? deviceName || serial : '默认设置 · 用于未单独配置的设备'}</small>
        </div>
        <button type="button" aria-label="关闭连接设置" onClick={onClose}><X size={20}/></button>
      </header>
      <div className="connection-fields">
        <section>
          <h3>快捷预设{preset === '自定义' && <span>自定义</span>}</h3>
          <div className="connection-presets">
            {Object.entries(presets).map(([name, quality]) => <button type="button" key={name}
              aria-pressed={name === preset} onClick={() => setSettings({ ...settings, ...quality })}>{name}</button>)}
          </div>
        </section>
        <section className="connection-video">
          <h3>画面</h3>
          <VideoSettings settings={settings} onChange={(key, value) => setSettings({ ...settings, [key]: value })}/>
          <small>分辨率限制画面最长边，保留设备原始比例。</small>
        </section>
        <section>
          <h3>声音</h3>
          <Switch title="转发设备声音" description="开启后由电脑播放，设备停止外放。" checked={settings.audio}
            onChange={audio => setSettings({ ...settings, audio })}/>
        </section>
        <section>
          <h3>设备行为</h3>
          <Switch title="保持唤醒" description="镜像期间防止设备自动休眠，包括返回主页后。" checked={settings.keepActive}
            onChange={keepActive => setSettings({ ...settings, keepActive })}/>
          <Switch title="连接时唤醒屏幕" description="开始镜像时点亮屏幕，设备被占用时跳过。" checked={settings.wakeOnConnect}
            onChange={wakeOnConnect => setSettings({ ...settings, wakeOnConnect })}/>
        </section>
        {serial && <section>
          <Switch title="记住此设备的设置" description="关闭后仅本次使用，下次选择设备时使用默认设置。"
            checked={remember} onChange={setRemember}/>
        </section>}
      </div>
      <footer>
        {mode !== 'save' && <small role="status">{mode === 'defer'
          ? '任务执行中，设置将在下次连接画面时生效。' : '镜像正在运行，应用设置时画面会短暂中断。'}</small>}
        <div>
          <button type="button" className="connection-reset" onClick={() => setSettings(defaults)}>
            <ArrowCounterClockwise size={16}/>恢复默认</button>
          <button type="button" className="ui-button" onClick={onClose}>取消</button>
          <button type="submit" className="ui-button ui-primary">{mode === 'reconnect' ? '应用并重连' : '保存设置'}</button>
        </div>
      </footer>
    </form>
  </dialog>;
}
