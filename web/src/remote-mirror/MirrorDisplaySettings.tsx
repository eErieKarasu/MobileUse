import { bitRates, frameRateLimits, sizeLimits, type MirrorSettings, type VideoKey } from './mirrorSettings';

type Props = {
  settings: MirrorSettings; onChange: (key: VideoKey, value: number) => void; disabled?: boolean;
};

export function VideoSettings({ settings, onChange, disabled }: Props) {
  return <>
    <label>
      <span>分辨率</span>
      <select className="ui-field" title="设置镜像画面的最长边" value={settings.maxSize} disabled={disabled}
        onChange={event => onChange('maxSize', Number(event.currentTarget.value))}>
        {sizeLimits.map(value => <option key={value} value={value}>{value ? `≤ ${value} px` : '原始'}</option>)}
      </select>
    </label>
    <label>
      <span>帧率上限</span>
      <select className="ui-field" value={settings.maxFps} disabled={disabled}
        onChange={event => onChange('maxFps', Number(event.currentTarget.value))}>
        {frameRateLimits.map(value => <option key={value} value={value}>{value ? `≤ ${value} FPS` : '不限'}</option>)}
      </select>
    </label>
    <label>
      <span>视频码率</span>
      <select className="ui-field" value={settings.bitRate} disabled={disabled}
        onChange={event => onChange('bitRate', Number(event.currentTarget.value))}>
        {bitRates.map(value => <option key={value} value={value}>{value} Mbps</option>)}
      </select>
    </label>
  </>;
}

export function MirrorDisplaySettings(props: Props) {
  return <div className="mirror-menu mirror-settings-menu" id="mirror-display-settings" role="group" aria-label="画面设置">
    <VideoSettings {...props}/>
  </div>;
}
