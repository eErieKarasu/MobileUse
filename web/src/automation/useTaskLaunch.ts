import { useEffect, useRef, useState } from 'react';
import { ApiError, read } from '../shared/api';

export type LaunchOptions = {
  game_id: string;
  tasks: string[];
  expected_serial?: string;
};

export type LaunchTask = {
  id: string;
  status: 'pending' | 'running' | 'completed' | 'failed' | 'skipped';
  run_id: string | null;
};

type Launch = {
  id: string;
  status: 'starting' | 'running' | 'finished' | 'failed';
  run_id: string | null;
  message: string;
  options: LaunchOptions | { game_id: string; task_id: string; kind: string };
  tasks?: LaunchTask[];
};

type Attempt = {
  id: string;
  sending: boolean;
  record?: Launch;
  rejection?: string;
  diagnostic?: string;
};

type Lookup = { id: string; record?: Launch; error?: string; missing?: boolean };

export function useTaskLaunch(id: string) {
  const [attempt, setAttempt] = useState<Attempt>();
  const [lookup, setLookup] = useState<Lookup>();
  const posting = useRef(false);
  const current = attempt?.id === id ? attempt : undefined;
  const result = lookup?.id === id ? lookup : undefined;
  const record = result?.record ?? current?.record;

  useEffect(() => {
    if (!id || current?.sending || current?.rejection) return;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let misses = 0;
    async function poll() {
      try {
        const value = await read<Launch>(`/api/launches/${encodeURIComponent(id)}`, abort.signal);
        if (abort.signal.aborted) return;
        setLookup({ id, record: value });
        if (value.status === 'finished' || value.status === 'failed') return;
        misses = 0;
      } catch (error) {
        if (abort.signal.aborted) return;
        if (error instanceof ApiError && error.status === 404 && ++misses >= 3) {
          setLookup({ id, missing: true, error: current?.diagnostic || '找不到这次启动记录，可重新点击开始执行。' });
          return;
        }
        setLookup(previous => ({
          id, record: previous?.id === id ? previous.record : undefined,
          error: error instanceof ApiError && error.status >= 500
            ? error.message : '正在重新连接，确认本次启动结果…',
        }));
      }
      timer = setTimeout(poll, 800);
    }
    void poll();
    return () => { abort.abort(); clearTimeout(timer); };
  }, [id, current]);

  async function start(options: LaunchOptions, track: (nextId: string) => void) {
    if (posting.current) return;
    posting.current = true;
    // Only an explicit click sends a POST. Reloading or reconnecting always uses GET.
    // A missing receipt is retried with the same request id to avoid a second launch.
    const requestId = id && result?.missing ? id : crypto.randomUUID();
    setLookup(undefined);
    setAttempt({ id: requestId, sending: true });
    track(requestId);
    try {
      const response = await fetch('/api/launches', {
        method: 'POST', credentials: 'same-origin', referrerPolicy: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ request_id: requestId, ...options }),
      });
      if (!response.ok) {
        const value = await response.json();
        const message = typeof value.error === 'string' ? value.error : '启动请求未被接受';
        setAttempt({ id: requestId, sending: false,
          ...(response.status < 500 ? { rejection: message } : { diagnostic: message }),
        });
        return;
      }
      const value: Launch = await response.json();
      setAttempt({ id: requestId, sending: false, record: value });
    } catch {
      // The server may have started the worker before the connection was lost.
      setAttempt({ id: requestId, sending: false });
    } finally {
      posting.current = false;
    }
  }

  const error = current?.rejection || result?.error || (record?.status === 'failed' ? record.message || '任务进程启动失败' : '');
  const pending = !!id && !current?.rejection && !result?.missing && record?.status !== 'finished' && record?.status !== 'failed';
  return { record, error, pending, sending: !!attempt?.sending, start };
}
