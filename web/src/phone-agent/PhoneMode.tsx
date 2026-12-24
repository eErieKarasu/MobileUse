import { ArrowUpLeft, Broadcast, StackSimple } from '@phosphor-icons/react';
import type { ChatExecution, PhoneMode } from './phoneChatState';

type SelectorProps = { mode: PhoneMode; change: (mode: PhoneMode) => void; locked: boolean };

export function ModeSelector({ mode, change, locked }: SelectorProps) {
  return <div role="group" aria-label="操作模式" className="ai-mode">
    <button type="button" disabled={locked} aria-pressed={mode === 'standard'} onClick={() => change('standard')}>
      <StackSimple aria-hidden="true"/>标准</button>
    <button type="button" disabled={locked} aria-pressed={mode === 'live'} onClick={() => change('live')}>
      <Broadcast aria-hidden="true"/>Live 实时</button>
  </div>;
}

const example = '向下浏览当前列表，看到「帮助与反馈」就停下，不要点击。';

export function LiveWelcome({ onExample }: { onExample?: (text: string) => void }) {
  return <div className="ai-empty ai-live-welcome">
    <svg width="104" height="76" viewBox="0 0 104 76" fill="none" aria-hidden="true">
      <rect x="3" y="22" width="98" height="33" rx="16.5" fill="var(--accent-soft)"/>
      <g stroke="currentColor" strokeWidth="1.8" strokeLinecap="round">
        <rect x="33" y="5" width="38" height="66" rx="9" fill="var(--surface)"/>
        <path d="M48 11h8M48 65h8M22 28v-4q0-4 4-4M82 28v-4q0-4-4-4M22 48v4q0 4 4 4M82 48v4q0 4-4 4"/>
        <path d="M41 21h21M41 27h12M41 49h21M41 55h16" opacity=".36"/>
        <path d="M16 38h72" strokeWidth="2.5"/>
        <circle cx="60" cy="38" r="4" fill="var(--surface)"/>
      </g>
    </svg>
    <div><h3>边看边操作</h3><p>AI 会跟随屏幕变化，逐步判断下一步操作。</p></div>
    {onExample && <button type="button" onClick={() => onExample(example)}>
      试试「找到帮助与反馈就停下」<ArrowUpLeft aria-hidden="true"/>
    </button>}
  </div>;
}

export function LiveStatus({ live, status }: { live: NonNullable<ChatExecution['live']>; status: ChatExecution['status'] }) {
  const active = status === 'running';
  const label = active ? (live.observations ? '观察中' : live.frames ? '分析首帧' : '正在连接')
    : status === 'stopping' ? '正在停止' : '实时观察已结束';
  return <div className="ai-live-status" data-active={active}>
    <span><Broadcast weight="bold" aria-hidden="true"/>Live · {label}</span>
    <span aria-live="off">采样 {live.frames} 帧 · 分析 {live.observations} 次</span>
  </div>;
}
