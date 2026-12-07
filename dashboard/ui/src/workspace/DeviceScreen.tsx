import { ArrowLeft, ArrowRight, DeviceMobile, Play } from '@phosphor-icons/react';
import { PreviewHeading, RemoteMirror } from '../remote-mirror/RemoteMirror';
import type { Run } from '../automation/types';
import { RecordedScreen } from '../automation/RecordedScreen';
import type { ChatTarget } from '../phone-agent/chatTarget';
import { ChatTargetOverlay } from '../phone-agent/ChatTargetOverlay';
import './device-screen.css';

// A run may publish a startup capture before it has a numbered step.
export type CaptureTarget = number | string;

type ScreenProps = {
  run: Run | null;
  visible: boolean;
  remote: boolean;
  chat: boolean;
  chatTarget?: ChatTarget | null;
  historicalChat: boolean;
  recordedOnly: boolean;
  serial?: string;
  checking: boolean;
  onConnectHome: () => void;
  selected: CaptureTarget | null;
  onChoose: (target: CaptureTarget | null) => void;
};

export function DeviceScreen({ run, visible, remote, chat, chatTarget, historicalChat, recordedOnly, serial, checking, onConnectHome, selected, onChoose }: ScreenProps) {
  const steps = run?.steps ?? [];
  const defaultFile = recordedOnly && selected === null ? run?.screenshot || steps.at(-1)?.screenshots.at(-1) : null;
  const stepIndex = steps.findIndex(step => step.number === selected || !!defaultFile && step.screenshots.includes(defaultFile));
  const step = steps[stepIndex];
  const selectedFile = typeof selected === 'string' ? selected : (!step && defaultFile) || undefined;
  const latestFile = run?.screenshot;
  const runFile = selectedFile || (latestFile && !steps.some(item => item.screenshots.includes(latestFile)) ? latestFile : undefined);
  const gameView = !remote && !chat;
  const reviewing = visible && gameView && !!(run && (step || selectedFile || recordedOnly));
  const offline = historicalChat || (visible && !reviewing && !recordedOnly && !serial);
  return <section className={gameView ? 'ui-card device-panel' : 'remote-device-view'} aria-label={gameView ? '实机画面' : undefined}>
    {gameView && <header className="device-heading">
      <h2><DeviceMobile size={18} />实机画面</h2>
      <span className="device-frame-label">{reviewing ? '截图回看' : '实时 · 只读'}</span>
      <div className="device-history">
        <div className="device-step-picker">
          {step && <button aria-label="上一步" disabled={stepIndex === 0} onClick={() => onChoose(steps[stepIndex - 1].number)}><ArrowLeft size={15}/></button>}
          <select aria-label="回看步骤截图" disabled={!steps.length && !runFile} value={step?.number ?? selectedFile ?? ''} onChange={event => {
            const value = event.target.value;
            onChoose(value === runFile ? runFile : Number(value));
          }}>
            <option value="" disabled>回看截图</option>
            {runFile && <option value={runFile}>运行截图</option>}
            {steps.map(item => <option key={item.number} value={item.number}>第 {item.number} 步</option>)}
          </select>
          {step && <button aria-label="下一步" disabled={stepIndex >= steps.length - 1} onClick={() => onChoose(steps[stepIndex + 1].number)}><ArrowRight size={15}/></button>}
        </div>
        {reviewing && !recordedOnly && <button className="ui-button device-action" onClick={() => onChoose(null)}><Play/>回到实时</button>}
      </div>
    </header>}
    {offline ? <div className={chat ? 'ui-card ai-device-player' : remote ? 'mirror-panel' : 'device-mirror-player'}>
      {chat && <PreviewHeading mode={historicalChat ? '任务回看' : '只读'}/>}
      <div className="mirror-device-offline">
        <div className="mirror-empty">
          <span className="mirror-empty-glyph" aria-hidden="true"><DeviceMobile size={28}/></span>
          <p role="status">{historicalChat ? '此任务未保存设备录像' : checking ? '正在检测设备…' : '请先连接设备'}</p>
          {!historicalChat && !checking && <button className="ui-button ui-on-canvas" onClick={onConnectHome}>
            前往主页连接<ArrowRight/>
          </button>}
        </div>
      </div>
    </div> : !recordedOnly && serial && <RemoteMirror key={serial} serial={serial}
      visible={visible && !reviewing} view={remote ? 'control' : chat ? 'preview' : 'embedded'}
      renderOverlay={chat && chatTarget ? frame => <ChatTargetOverlay target={chatTarget} frame={frame}/> : undefined}/>}
    {reviewing && run && <RecordedScreen key={`${run.id}/${selected}`} run={run} step={step} selectedFile={selectedFile}/>}
  </section>;
}
