export type ScreenPoint = { x: number; y: number; width: number; height: number };
export type TouchAction = 'down' | 'move' | 'up' | 'cancel';
export type DeviceCommand = 'back' | 'home' | 'recents' | 'wake' | 'rotate' | 'reboot';
export type MirrorInput = ({ action: TouchAction } & ScreenPoint) | { action: DeviceCommand };

export function screenPoint(canvas: HTMLCanvasElement, clientX: number, clientY: number): ScreenPoint {
  const { left, top, width, height } = canvas.getBoundingClientRect();
  const pixel = (offset: number, displaySize: number, frameSize: number) =>
    Math.max(0, Math.min(frameSize - 1, Math.floor(offset * frameSize / displaySize)));
  return {
    x: pixel(clientX - left, width, canvas.width),
    y: pixel(clientY - top, height, canvas.height),
    width: canvas.width,
    height: canvas.height,
  };
}

// Only one request may be in flight. Keep the latest position for each drag,
// preserving gesture boundaries even when the HTTP connection slows down.
export function inputQueue(send: (input: MirrorInput) => Promise<void>, fail: (error: unknown) => void,
  signal: AbortSignal) {
  const pending: MirrorInput[] = [];
  let sending = false;
  let failed = false;
  async function drain() {
    sending = true;
    try {
      while (pending.length && !signal.aborted) await send(pending.shift()!);
    } catch (error) {
      failed = true;
      if (!signal.aborted) fail(error);
    } finally {
      sending = false;
    }
  }
  return (input: MirrorInput) => {
    if (signal.aborted || failed) return;
    if (input.action === 'move' && pending.at(-1)?.action === 'move') pending.pop();
    if (pending.length >= 32) {
      failed = true;
      fail(new Error('设备响应过慢，已断开控制。请重新连接。'));
      return;
    }
    pending.push(input);
    if (!sending) void drain();
  };
}
