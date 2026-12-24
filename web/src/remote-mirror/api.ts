import { ApiError } from '../shared/api.ts';

export type MirrorSession = { id: string; serial: string; control: boolean; audio: boolean; wake_skipped: boolean };
type MirrorOptions = {
  max_size: number; max_fps: number; expected_serial?: string; audio: boolean;
  video_bit_rate: number; keep_active: boolean; wake_on_connect: boolean;
  view_only?: boolean; managed_control?: boolean;
};
export const mirrorPath = (session: MirrorSession) => '/api/mirror/sessions/' + encodeURIComponent(session.id);

async function checkedMirror(response: Response) {
  if (response.ok) return response;
  const problem = await response.json().catch(() => ({}));
  throw new ApiError(response.status, problem.error || `镜像请求失败（HTTP ${response.status}）。`);
}

export function postMirror(path: string, body: object, options: Pick<RequestInit, 'signal' | 'keepalive'> = {}) {
  return fetch(path, {
    method: 'POST', credentials: 'same-origin', referrerPolicy: 'same-origin',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), ...options,
  }).then(checkedMirror);
}

export async function mirrorMedia(path: string, media: 'video' | 'audio', signal: AbortSignal) {
  const response = await checkedMirror(await fetch(path + '/' + media, { signal, cache: 'no-store' }));
  if (!response.body) throw new Error(media === 'video' ? '浏览器无法读取设备视频流。' : '浏览器无法读取设备音频流。');
  return response.body;
}

// Reserve in call order, including requests that haven't received a server receipt.
function leaseQueue() {
  let available = Promise.resolve();
  return () => {
    const previous = available;
    let released!: () => void;
    available = new Promise<void>(resolve => { released = resolve; });
    return { previous, released };
  };
}

const reserveMirror = leaseQueue();

export async function openMirrorSession(options: MirrorOptions, signal: AbortSignal): Promise<MirrorSession> {
  const { previous, released } = reserveMirror();
  let session: MirrorSession;
  try {
    await previous;
    signal.throwIfAborted();
    // Even if the view leaves mid-request, we need the receipt to close the session.
    const response = await postMirror('/api/mirror/sessions', options);
    session = await response.json();
  } catch (error) {
    released();
    throw error;
  }
  const close = () => {
    void postMirror(mirrorPath(session) + '/close', {}, { keepalive: true }).catch(() => {}).finally(released);
  };
  if (signal.aborted) {
    close();
    signal.throwIfAborted();
  }
  signal.addEventListener('abort', close, { once: true });
  return session;
}

export function mirrorControlLease(path: string, media: AbortSignal, onUnconfirmed: (message: string) => void) {
  const reserve = leaseQueue();
  return async (signal: AbortSignal): Promise<string | null> => {
    const { previous, released } = reserve();
    let token: string | null = null;
    try {
      await previous;
      signal.throwIfAborted();
      media.throwIfAborted();
      // A view change cancels input immediately; receive the grant so it can be returned.
      const response = await postMirror(path + '/control', {}, { signal: media });
      const receipt = await response.json();
      if (receipt.token !== null && !(typeof receipt.token === 'string' && receipt.token)) {
        throw new Error('设备返回了无效的控制凭据。');
      }
      token = receipt.token;
    } catch (error) {
      released();
      if (!media.aborted && !(error instanceof ApiError) && error !== signal.reason) {
        onUnconfirmed('无法确认设备控制权，镜像已断开。');
      }
      throw error;
    }
    if (token === null) { released(); return null; }
    const release = async () => {
      // Releasing a token is idempotent. A session close also releases its grant.
      for (let attempt = 0; attempt < 2 && !media.aborted; attempt++) {
        try {
          await postMirror(path + '/release', { token }, { signal: media });
          return;
        } catch { /* The server may have released it even if the receipt was lost. */ }
      }
      if (!media.aborted) onUnconfirmed('无法确认设备控制权已释放，镜像已断开。');
    };
    const endVisit = () => { void release().finally(released); };
    if (signal.aborted) {
      endVisit();
      signal.throwIfAborted();
    }
    signal.addEventListener('abort', endVisit, { once: true });
    return token;
  };
}
