const sampleRate = 48000;
const blockFrames = 960; // 20 ms of interleaved stereo PCM, signed 16-bit little-endian.
const blockBytes = blockFrames * 4;

// Start the video session immediately even if the browser needs a gesture for sound.
export function preparePreviewAudio(signal: AbortSignal, onNeedsGesture: (needed: boolean) => void) {
  signal.throwIfAborted();
  const context = new AudioContext({ latencyHint: 'interactive' });
  signal.addEventListener('abort', () => {
    if (context.state !== 'closed') void context.close().catch(() => {});
  }, { once: true });
  function report() {
    if (!signal.aborted && context.state !== 'closed') onNeedsGesture(context.state !== 'running');
  }
  function unlock() {
    if (signal.aborted || context.state === 'closed') return;
    if (context.state !== 'running') void context.resume().then(report, report);
    report(); // resume() may stay pending until the first user gesture.
  }
  context.addEventListener('statechange', report, { signal });
  unlock();
  return { context, unlock };
}

export async function playMirrorAudio(context: AudioContext, body: ReadableStream<Uint8Array>, signal: AbortSignal) {
  const reader = body.getReader();
  const block = new Uint8Array(blockBytes);
  const samples = new DataView(block.buffer);
  let filled = 0;
  let discardPartial = false;
  let nextStart = 0;

  function schedule() {
    const now = context.currentTime;
    // Drop excess live audio after a network burst instead of accumulating latency.
    if (context.state !== 'running' || nextStart - now >= 0.12) return;
    const buffer = context.createBuffer(2, blockFrames, sampleRate);
    const left = buffer.getChannelData(0);
    const right = buffer.getChannelData(1);
    for (let frame = 0; frame < blockFrames; frame++) {
      left[frame] = samples.getInt16(frame * 4, true) / 32768;
      right[frame] = samples.getInt16(frame * 4 + 2, true) / 32768;
    }
    const source = context.createBufferSource();
    source.buffer = buffer;
    source.connect(context.destination);
    if (nextStart <= now) nextStart = now + 0.03;
    source.start(nextStart);
    nextStart += buffer.duration;
  }

  const cancel = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener('abort', cancel, { once: true });
  try {
    signal.throwIfAborted();
    for (;;) {
      const { done, value } = await reader.read();
      signal.throwIfAborted();
      if (done) throw new Error('设备音频流已结束，可重新连接以恢复声音。');
      if (context.state !== 'running') {
        // Drain live audio during autoplay suspension, preserving PCM block alignment.
        filled = (filled + value.length) % blockBytes;
        discardPartial = filled !== 0;
        continue;
      }
      for (let offset = 0; offset < value.length;) {
        const count = Math.min(blockBytes - filled, value.length - offset);
        block.set(value.subarray(offset, offset + count), filled);
        offset += count;
        filled += count;
        if (filled === blockBytes) {
          if (!discardPartial) schedule();
          discardPartial = false;
          filled = 0;
        }
      }
    }
  } finally {
    signal.removeEventListener('abort', cancel);
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}
