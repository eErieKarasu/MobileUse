import { useCallback, useEffect, useRef } from 'react';
import { mirrorMedia } from './api';
import { playMirror } from './mirrorVideo';

type PlaybackEvents = {
  onResize: (size: string) => void;
  onError: (message: string) => void;
  onDraw?: (receivedAt: number | null, drawnAt: number) => void;
};

export function useMirrorView() {
  const stage = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);

  const layout = useCallback(() => {
    const container = stage.current;
    const surface = canvas.current;
    if (!container || !surface || !surface.height) return;
    const area = container.getBoundingClientRect();
    if (area.width <= 0 || area.height <= 0) return;
    const ratio = surface.width / surface.height;
    const frameWidth = Math.min(area.width, area.height * ratio);
    const frameHeight = frameWidth / ratio;
    container.style.setProperty('--frame-width', frameWidth + 'px');
    container.style.setProperty('--frame-height', frameHeight + 'px');
  }, []);

  useEffect(() => {
    const observer = new ResizeObserver(layout);
    if (stage.current) observer.observe(stage.current);
    return () => observer.disconnect();
  }, [layout]);

  const preparePlayer = useCallback(() => {
    if (typeof VideoDecoder === 'undefined') {
      throw new Error('当前页面无法使用视频解码。请用支持 WebCodecs 的浏览器通过 localhost 或 127.0.0.1 打开控制台。');
    }
    const surface = canvas.current;
    const context = surface?.getContext('2d', { alpha: false });
    if (!surface || !context) throw new Error('浏览器无法显示设备画面。');
    const play = async (path: string, signal: AbortSignal, events: PlaybackEvents) => {
      const video = await mirrorMedia(path, 'video', signal);
      let previousSize = '';
      await playMirror(video, signal, (frame, receivedAt) => {
        const width = frame.displayWidth;
        const height = frame.displayHeight;
        const size = `${width} × ${height}`;
        if (size !== previousSize) {
          surface.width = width;
          surface.height = height;
          layout();
          previousSize = size;
          events.onResize(size);
        }
        context.drawImage(frame, 0, 0, width, height);
        events.onDraw?.(receivedAt, performance.now());
      }, events.onError);
    };
    return { surface, play };
  }, [layout]);

  return { stage, canvas, layout, preparePlayer };
}
