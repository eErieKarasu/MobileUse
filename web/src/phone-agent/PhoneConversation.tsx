import { useLayoutEffect, useMemo, useRef, useState } from 'react';
import { ArrowBendUpLeft, ArrowUp, ChatCircleDots, PencilSimple, Robot, Stop } from '@phosphor-icons/react';
import { AgentSteps } from './AgentExecution';
import { showResult } from './executionTimeline';
import { chatTurns, type PhoneMode } from './phoneChatState';
import { usePhoneChat } from './usePhoneChat';
import type { ChatTarget } from './chatTarget';
import { LiveWelcome, ModeSelector } from './PhoneMode';
import './phone-chat.css';

type Props = {
  visible: boolean; serial: string | null; connected: boolean; turn: string | null;
  otherDevice: boolean; drafts: Map<string, string>; onTarget: (target: ChatTarget | null) => void;
  onLiveTurn: (turn: string | null) => void; onReturn: () => void;
};

function Message({ role, text, onEdit }: { role: 'user' | 'assistant'; text: string; onEdit?: () => void }) {
  return <div className="ai-message" data-role={role}>
    {role === 'assistant' && <span className="ai-avatar" aria-hidden="true"><Robot size={18}/></span>}
    {onEdit && <button type="button" className="ai-edit-command" aria-label="调整指令" title="调整指令" onClick={onEdit}>
      <PencilSimple aria-hidden="true"/>
    </button>}
    <p><span className="sr-only">{role === 'user' ? '你' : 'AI'}：</span>{text}</p>
  </div>;
}

export function PhoneConversation({ visible, serial, connected, turn, otherDevice, drafts, onTarget, onLiveTurn, onReturn }: Props) {
  const chat = usePhoneChat(visible && (!!serial || !!turn), serial, turn, drafts);
  const [mode, setMode] = useState<PhoneMode>('standard');
  const input = useRef<HTMLTextAreaElement>(null);
  const log = useRef<HTMLDivElement>(null);
  const atEnd = useRef(!turn);
  const snapshot = chat.snapshot;
  const selected = chat.active ? (snapshot?.execution?.live ? 'live' : 'standard') : mode;
  const live = selected === 'live';
  const liveTurn = !otherDevice && chat.active ? snapshot?.turn_id ?? null : null;
  const historical = !!turn && turn !== liveTurn;
  const pendingGoal = !turn ? chat.pendingGoal : null;
  const turns = useMemo(() => chatTurns(snapshot, turn), [snapshot, turn]);
  const stopping = chat.stopping || (!chat.sending && snapshot?.status === 'stopping' && !historical);
  const editableTurn = !turn && !chat.active && !chat.sending && !stopping ? snapshot?.execution?.id : null;
  const loading = (!!serial || !!turn) && !chat.ready;
  const canSend = !turn && connected && chat.ready && !chat.active && !chat.sending && !stopping && !!chat.draft.trim();

  useLayoutEffect(() => {
    onLiveTurn(visible ? liveTurn : null);
    return () => onLiveTurn(null);
  }, [visible, liveTurn, onLiveTurn]);
  useLayoutEffect(() => {
    onTarget(visible && !historical && snapshot?.status === 'running' ? snapshot.target ?? null : null);
    return () => onTarget(null);
  }, [visible, historical, snapshot?.target, snapshot?.status, onTarget]);
  useLayoutEffect(() => {
    // Opening a running task from recent activity follows its live steps.
    if (turn && turn === liveTurn) {
      atEnd.current = true;
      if (log.current) log.current.scrollTop = log.current.scrollHeight;
    }
  }, [turn, liveTurn]);
  useLayoutEffect(() => {
    const element = log.current;
    if (!visible || !element) return;
    const follow = () => {
      if (atEnd.current && !element.querySelector('details:focus-within')) element.scrollTop = element.scrollHeight;
    };
    follow();
    const observer = new ResizeObserver(follow);
    observer.observe(element);
    if (element.firstElementChild) observer.observe(element.firstElementChild);
    return () => observer.disconnect();
  }, [visible]);

  function send() {
    if (!canSend) return;
    atEnd.current = true;
    void chat.send(mode);
  }

  if (!visible) return null;
  return <section className="ai-conversation" aria-labelledby="agent-conversation-title">
    <header className="ai-pane-header">
      <h2 id="agent-conversation-title"><ChatCircleDots aria-hidden="true"/>对话记录</h2>
      {historical ? <button type="button" className="ui-button" onClick={onReturn}><ArrowBendUpLeft/>返回当前工作区</button>
        : (chat.canStop || stopping) && <button type="button" className="ui-button agent-stop" disabled={stopping}
          onClick={() => void chat.stop()}><Stop weight="fill"/>{stopping ? '正在停止…' : '停止执行'}</button>}
    </header>
    <div className="ai-messages" role="region" tabIndex={0} aria-label="对话消息与执行步骤" ref={log} onScroll={event => {
      const { scrollTop, clientHeight, scrollHeight } = event.currentTarget;
      atEnd.current = scrollHeight - clientHeight - scrollTop < 32;
    }}>
      <div role="log" aria-live="polite" aria-label="对话消息">
        {turns.map(row => <div className="ai-turn" key={row.id}>
          {row.goal && <Message role="user" text={row.goal} onEdit={row.id === editableTurn ? () => {
            chat.setDraft(row.goal);
            input.current?.focus();
          } : undefined}/>}
          {row.replies.map((text, index) => <Message key={index} role="assistant" text={text}/>)}
          {row.execution && <AgentSteps execution={row.execution}/>}
          {row.execution && showResult(row.execution) && <Message role="assistant" text={row.execution.result}/>}
        </div>)}
        {pendingGoal !== null && <div className="ai-turn">
          {pendingGoal && <Message role="user" text={pendingGoal}/>}
          <AgentSteps execution={null}/>
        </div>}
        {!turns.length && pendingGoal === null && live && !turn && !loading
          ? <LiveWelcome onExample={chat.draft.trim() ? undefined : text => {
            chat.setDraft(text);
            input.current?.focus();
          }}/>
          : !turns.length && pendingGoal === null && <div className="ai-empty"><ChatCircleDots aria-hidden="true" size={24}/>
          <p>{loading ? '正在读取对话…' : '暂无对话记录'}</p></div>}
      </div>
    </div>
    {chat.error && <p className="ai-chat-error" role="alert">{chat.error}</p>}
    {!turn && <form className="ai-composer" onSubmit={event => { event.preventDefault(); send(); }}>
      <div className="ai-composer-heading">
        <label htmlFor="agent-command">任务指令</label>
        <ModeSelector mode={selected} change={setMode} locked={chat.active || chat.sending || stopping}/>
      </div>
      {live && <p className="ai-sharing-note" id="live-notice">
        {stopping ? '正在停止观察和操作…' : chat.active || chat.sending
          ? '任务期间持续分享手机画面，切换页面后仍会运行。'
          : '发送后将持续向模型分享变化画面，可能增加费用。任务结束即停止。'}
      </p>}
      <div className="ai-composer-field">
        <textarea id="agent-command" ref={input} aria-describedby={live ? 'live-notice' : undefined} rows={2} maxLength={2000} readOnly={chat.sending} value={chat.draft}
          placeholder={!connected ? '连接设备后即可发送指令' : chat.active ? '可提前编写下一条指令…' : live ? '描述要寻找的内容和停止条件…' : '描述想让 AI 在设备上完成的任务…'}
          onChange={event => chat.setDraft(event.target.value)}
          onKeyDown={event => {
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) {
              event.preventDefault();
              send();
            }
          }}/>
        <button type="submit" className="ai-chat-action" aria-label="发送指令" title="发送指令" disabled={!canSend}>
          <ArrowUp size={20} weight="bold"/>
        </button>
      </div>
    </form>}
  </section>;
}
