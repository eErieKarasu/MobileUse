import { useEffect, useState } from 'react';
import { read } from './api';

// Both endpoints publish complete snapshots. Once the stream has delivered one,
// a slower initial HTTP response must not take the displayed run back in time.
export function useSnapshot<T>(path: string, eventName?: string) {
  const [snapshot, setSnapshot] = useState<{ path: string; data: T } | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    setError('');
    if (!path) return;
    const abort = new AbortController();
    let streamed = false;
    const accept = (data: T) => {
      if (abort.signal.aborted) return;
      setSnapshot({ path, data });
      setError('');
    };
    read<T>(path, abort.signal).then(data => {
      if (!streamed) accept(data);
    }).catch(e => {
      if (!abort.signal.aborted && !streamed) setError(e.message);
    });
    if (!eventName) return () => abort.abort();
    const events = new URL(path, location.origin);
    events.pathname += '/events';
    const stream = new EventSource(events);
    stream.addEventListener(eventName, (event: MessageEvent<string>) => {
      if (abort.signal.aborted) return;
      try {
        accept(JSON.parse(event.data));
        streamed = true;
      } catch {
        setError('实时记录无法解析');
      }
    });
    return () => { abort.abort(); stream.close(); };
  }, [path, eventName]);
  return { data: snapshot?.path === path ? snapshot.data : null, error };
}
