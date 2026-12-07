import { ApiError } from '../shared/api';
import { mirrorMedia, mirrorPath, type MirrorSession } from './api';
import { playMirrorAudio } from './mirrorAudio';

export { preparePreviewAudio } from './mirrorAudio';

export async function playSessionAudio(session: MirrorSession, context: AudioContext,
  signal: AbortSignal, onNotice: (message: string) => void) {
  try {
    if (signal.aborted || context.state === 'closed') return;
    if (!session.audio) {
      onNotice('设备未提供音频，当前仅播放画面。');
      return;
    }
    const body = await mirrorMedia(mirrorPath(session), 'audio', signal);
    await playMirrorAudio(context, body, signal);
  } catch (reason) {
    if (!signal.aborted && context.state !== 'closed') {
      onNotice(reason instanceof ApiError ? reason.message : '设备音频播放中断，可重新连接以恢复声音。');
    }
  } finally {
    if (context.state !== 'closed') void context.close().catch(() => {});
  }
}
