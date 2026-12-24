import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, read } from '../shared/api';
import { acceptChatSnapshot, chatStopRequest, type ChatSnapshot, type ChatState, type PhoneMode } from './phoneChatState';

const PENDING_KEY = 'mobileuse.chat.pendingTurn';

function initialChat(key: string): ChatState {
  // Only the id survives a reload. Restoring a tab must never resend a command.
  let pendingId: string | null = null;
  try { pendingId = sessionStorage.getItem(key); } catch { /* Storage is optional. */ }
  return { snapshot: null, pendingId };
}

async function postChat(path: string, body: object): Promise<ChatSnapshot> {
  const response = await fetch('/api/chat/' + path, {
    method: 'POST', credentials: 'same-origin', referrerPolicy: 'same-origin',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    signal: AbortSignal.timeout(10000),
  });
  const value = await response.json();
  if (!response.ok) throw new ApiError(response.status, value.error || '请求失败，请重试。');
  return value;
}

export function usePhoneChat(visible: boolean, serial: string | null, turn: string | null, drafts: Map<string, string>) {
  const key = serial ? PENDING_KEY + '.' + encodeURIComponent(serial) : PENDING_KEY;
  const [state, setState] = useState(() => initialChat(key));
  const current = useRef(state);
  const [draft, changeDraft] = useState(() => drafts.get(key) || '');
  function setDraft(value: string) {
    if (value) drafts.set(key, value);
    else drafts.delete(key);
    changeDraft(value);
  }
  const [ready, setReady] = useState(false);
  const [networkError, setNetworkError] = useState('');
  const [commandError, setCommandError] = useState('');
  const [submittedGoal, setSubmittedGoal] = useState('');
  const [stopping, setStopping] = useState(false);
  const stopId = useRef<string | null>(null);

  const update = useCallback((next: ChatState) => {
    if (next === current.current) return;
    if (next.pendingId !== current.current.pendingId) {
      try {
        if (next.pendingId) sessionStorage.setItem(key, next.pendingId);
        else if (sessionStorage.getItem(key) === current.current.pendingId) sessionStorage.removeItem(key);
      } catch { /* The current page can operate without storage. */ }
      setCommandError('');
    }
    current.current = next;
    setState(next);
  }, [key]);

  const accept = useCallback((receipt: ChatSnapshot) => {
    update(acceptChatSnapshot(current.current, receipt));
    const id = stopId.current;
    if (id && (receipt.cancelled_turn_id === id || (receipt.turn_id === id
        && receipt.status !== 'running' && receipt.status !== 'stopping'))) {
      stopId.current = null;
      setStopping(false);
      setCommandError('');
    }
  }, [update]);

  useEffect(() => {
    setReady(false);
    if (!visible) return;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let historyRevision: number | undefined;
    async function poll() {
      try {
        const signal = AbortSignal.any([abort.signal, AbortSignal.timeout(8000)]);
        const query = new URLSearchParams();
        if (serial) query.set('serial', serial);
        if (turn) query.set('turn', turn);
        else {
          query.set('history', '1');
          if (historyRevision !== undefined) query.set('since', String(historyRevision));
        }
        const path = '/api/chat' + (query.size ? '?' + query : '');
        const next = await read<ChatSnapshot>(path, signal);
        if (abort.signal.aborted) return;
        accept(next);
        if (next.executions && current.current.snapshot?.revision === next.revision) historyRevision = next.revision;
        setReady(true);
        setNetworkError('');
      } catch {
        if (abort.signal.aborted) return;
        setNetworkError('暂时无法更新执行记录，正在重新连接…');
      }
      const snapshot = current.current.snapshot;
      const status = turn ? snapshot?.execution?.status : snapshot?.status;
      timer = setTimeout(poll, status === 'running' || status === 'stopping' || current.current.pendingId ? 350 : 1200);
    }
    void poll();
    return () => { abort.abort(); clearTimeout(timer); };
  }, [accept, visible, serial, turn]);

  const snapshot = state.snapshot;
  const active = snapshot?.status === 'running' || snapshot?.status === 'stopping';

  async function send(mode: PhoneMode) {
    const text = draft.trim();
    if (turn || !serial || !text || !ready || current.current.pendingId || stopId.current || active) return;
    const requestId = crypto.randomUUID();
    setSubmittedGoal(text);
    update({ ...current.current, pendingId: requestId });
    setDraft('');
    try {
      accept(await postChat('messages', { request_id: requestId, text, expected_serial: serial, mode }));
    } catch (error) {
      if (current.current.pendingId !== requestId) return;
      if (error instanceof ApiError && error.status < 500) {
        update({ ...current.current, pendingId: null });
        setDraft(text);
        setCommandError(error.message);
      } else {
        // The worker may already be active. Keep its stop button available.
        setCommandError('尚未收到发送回执，可以点击停止取消这条指令。');
      }
    }
  }

  async function stop() {
    const body = chatStopRequest(current.current, turn);
    if (!body || stopId.current) return;
    const id = body.turn_id;
    stopId.current = id;
    setStopping(true);
    setCommandError('');
    try {
      const receipt = await postChat('stop', { ...body, expected_serial: serial || undefined });
      // A new turn may already have started. Only the scoped poll can replace a historical record.
      if (!turn || receipt.turn_id === turn) accept(receipt);
    } catch (error) {
      if (chatStopRequest(current.current, turn)?.turn_id === id) {
        setCommandError(error instanceof ApiError ? error.message : '尚未确认停止，请再次点击停止。');
      }
    } finally {
      if (stopId.current === id) {
        stopId.current = null;
        setStopping(false);
      }
    }
  }

  return { snapshot, active, ready, sending: !!state.pendingId,
    pendingGoal: state.pendingId ? submittedGoal : null,
    canStop: !!chatStopRequest(state, turn), stopping,
    draft, setDraft, send, stop, error: commandError || networkError };
}
