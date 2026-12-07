import { frameRateLimits, sizeLimits, type MirrorSettings } from './mirrorSettings';

export function MirrorDisplaySettings({ settings, onChange, disabled }: {
  settings: MirrorSettings; onChange: (key: keyof MirrorSettings, value: number) => void;
  disabled: boolean;
}) {
  return <div className="mirror-menu mirror-settings-menu" id="mirror-display-settings" role="group" aria-label="画面设置">
    <label>
      <span>帧率上限</span>
      <select className="ui-field" id="mirror-max-fps" value={settings.maxFps} disabled={disabled}
        onChange={event => onChange('maxFps', Number(event.currentTarget.value))}>
        {frameRateLimits.map(value => <option key={value} value={value}>{value ? `≤ ${value} FPS` : '不限'}</option>)}
      </select>
    </label>
    <label>
      <span>分辨率</span>
      <select className="ui-field" id="mirror-max-size" title="设置镜像画面的最长边" value={settings.maxSize} disabled={disabled}
        onChange={event => onChange('maxSize', Number(event.currentTarget.value))}>
        {sizeLimits.map(value => <option key={value} value={value}>{value ? `≤ ${value} px` : '原始'}</option>)}
      </select>
    </label>
  </div>;
}
