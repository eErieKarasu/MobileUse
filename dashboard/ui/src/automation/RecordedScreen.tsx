import { useState, type CSSProperties } from 'react';
import { ArrowSquareOut, Crosshair, DownloadSimple, Image as ImageIcon, Info, Minus, Plus } from '@phosphor-icons/react';
import type { Bounds, Run, Step } from './types';

type ImageInfo = {source: string; width: number; height: number};

function Overlay({ step, width, height }: { step: Step; width: number; height: number }) {
  const decision = step.decision;
  const reviewed = step.target_reviews.at(-1)?.target_location?.candidates?.[0]?.bounds;
  const point = decision?.move?.action === 'tap' ? decision.move.args : null;
  const box = (bounds: Bounds, kind: string) => (
    <rect className={kind} x={bounds.left} y={bounds.top}
      width={bounds.right - bounds.left} height={bounds.bottom - bounds.top} rx="7" />
  );
  return (
    <svg className="device-overlay" viewBox={`0 0 ${width} ${height}`} aria-label="目标框与点击落点">
      {decision?.target_bounds && box(decision.target_bounds, 'proposed-box')}
      {reviewed && box(reviewed, 'review-box')}
      {point && <g className="tap-point">
        <circle cx={point.x} cy={point.y} r={Math.max(width / 130, 10)} />
        <path d={`M${point.x - 32},${point.y}h64 M${point.x},${point.y - 32}v64`} />
      </g>}
    </svg>
  );
}

export function RecordedScreen({ run, step, selectedFile }: { run: Run; step?: Step; selectedFile?: string }) {
  const [show, setShow] = useState(true);
  const [zoom, setZoom] = useState(1);
  const [chosen, setChosen] = useState('');
  const [imageInfo, setImageInfo] = useState<ImageInfo | null>(null);
  const [failedSource, setFailedSource] = useState('');
  const files = step?.screenshots ?? [];
  const filename = files.includes(chosen) ? chosen : files.at(-1) ?? selectedFile;
  const capturedAt = filename && run.screenshot_times?.[filename];
  const captureTime = capturedAt ? new Date(capturedAt) : null;
  const source = filename ? `/api/runs/${run.id}/images/${filename}` : '';
  const failed = !!source && failedSource === source;
  const size = imageInfo?.source === source ? imageInfo : null;
  const hasOverlay = !!(step?.decision?.target_bounds || step?.decision?.move?.action === 'tap' || step?.target_reviews.at(-1)?.target_location?.candidates?.length);
  const chooseFile = (file: string) => {
    setChosen(file);
    setFailedSource('');
    setZoom(1);
  };
  return (
    <div className="device-body">
      <div className="device-viewer">
        <div className="capture-scroll">
          {source && !failed ? (
            <div className="capture-image" style={{ '--capture-ratio': size ? size.width / size.height : 1, '--capture-zoom': zoom } as CSSProperties}>
              <div className="device-glass">
                <img key={source} src={source} alt={step ? `第 ${step.number} 步的设备截图` : '运行记录中的设备截图'}
                  onLoad={event => setImageInfo({source, width: event.currentTarget.naturalWidth, height: event.currentTarget.naturalHeight})}
                  onError={() => setFailedSource(source)} />
                {show && hasOverlay && size && step && <Overlay step={step} width={size.width} height={size.height} />}
              </div>
            </div>
          ) : <div className="device-empty"><ImageIcon size={30} />
            <strong>{failed ? '无法读取截图' : step ? '本步没有截图' : '暂无设备截图'}</strong>
            {failed && <span>{filename}</span>}
          </div>}
        </div>
        {files.length > 1 && <div className="device-frame-nav">
          <select className="ui-field device-file-picker" aria-label="选择本步截图" title={filename} value={filename}
            onChange={event => chooseFile(event.target.value)}>
            {files.map((file, index) => <option key={file} value={file} title={file}>画面 {index + 1} / {files.length}</option>)}
          </select>
        </div>}
      </div>
      {source && <div className="device-sidebar">
        <div className="device-actions">
          {!failed && <>
            <a className="ui-button device-action" href={source} target="_blank" rel="noreferrer"><ArrowSquareOut/>查看原图</a>
            <a className="ui-button device-action" href={source} download={filename}><DownloadSimple/>下载截图</a>
            <button className="ui-button device-action" disabled={!hasOverlay} aria-pressed={hasOverlay && show} onClick={() => setShow(!show)} aria-label="显示目标与落点">
              <Crosshair/>目标与落点
            </button>
            <div className="device-zoom" role="group" aria-label="画面缩放">
              <button aria-label="缩小" disabled={zoom <= 1} onClick={() => setZoom(zoom - .5)}><Minus size={14} /></button>
              <span>{zoom * 100}%</span>
              <button aria-label="放大" disabled={zoom >= 3} onClick={() => setZoom(zoom + .5)}><Plus size={14} /></button>
            </div>
          </>}
        </div>
        {filename && <div className="device-info">
          <h3><Info size={15} />画面信息</h3>
          <dl>
            <div><dt>分辨率</dt><dd>{size && !failed ? `${size.width} × ${size.height}` : '—'}</dd></div>
            <div><dt>截图时间</dt><dd>{captureTime && Number.isFinite(captureTime.getTime())
              ? <time dateTime={capturedAt}>{captureTime.toLocaleTimeString('zh-CN', {hour12: false, timeZone: 'Asia/Shanghai'})}</time> : '未记录'}</dd></div>
          </dl>
        </div>}
      </div>}
    </div>
  );
}
