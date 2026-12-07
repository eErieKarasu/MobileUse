// A fetch chunk may contain part of a record or several complete records.
async function* packets(body: ReadableStream<Uint8Array>) {
  const reader = body.getReader();
  let chunk: Uint8Array = new Uint8Array(0);
  let offset = 0;

  async function readBytes(size: number) {
    const bytes = new Uint8Array(size);
    let filled = 0;
    while (filled < size) {
      if (offset === chunk.length) {
        const next = await reader.read();
        if (next.done) throw new Error('设备视频流已结束，请重新连接。');
        chunk = next.value;
        offset = 0;
      }
      const count = Math.min(size - filled, chunk.length - offset);
      bytes.set(chunk.subarray(offset, offset + count), filled);
      filled += count;
      offset += count;
    }
    return bytes;
  }

  try {
    for (;;) {
      const header = new DataView((await readBytes(13)).buffer);
      const kind = header.getUint8(0);
      const size = header.getUint32(1);
      if (kind > 2 || size === 0 || size > 16 * 1024 * 1024) throw new Error('设备发送了无效的视频帧。');
      yield { kind, data: await readBytes(size), timestamp: Number(header.getBigUint64(5)) };
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

function avcCodec(config: Uint8Array) {
  // Annex B prefixes are 00 00 01 or 00 00 00 01. SPS contains the AVC profile,
  // compatibility flags and level immediately after its NAL header.
  for (let i = 2; i + 4 < config.length; i++) {
    if (config[i - 2] || config[i - 1] || config[i] !== 1 || (config[i + 1] & 31) !== 7) continue;
    const suffix = Array.from(config.subarray(i + 2, i + 5), byte => byte.toString(16).padStart(2, '0')).join('');
    return 'avc1.' + suffix;
  }
  throw new Error('设备视频缺少 H.264 编码参数。');
}

function waitForDecoder(decoder: VideoDecoder, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    function ready() {
      decoder.removeEventListener('dequeue', ready);
      signal.removeEventListener('abort', ready);
      if (signal.aborted) reject(signal.reason);
      else resolve();
    }
    decoder.addEventListener('dequeue', ready);
    signal.addEventListener('abort', ready);
    if (signal.aborted || decoder.decodeQueueSize <= 8) ready();
  });
}

export async function playMirror(body: ReadableStream<Uint8Array>, signal: AbortSignal,
  draw: (frame: VideoFrame, receivedAt: number | null) => void, onError: (message: string) => void) {
  // Match local receive times to reordered decoder output using the original Android PTS.
  const arrivals = new Map<number, number | null>();
  const decoder = new VideoDecoder({
    output(frame) {
      const receivedAt = arrivals.get(frame.timestamp) ?? null;
      arrivals.delete(frame.timestamp);
      try {
        if (!signal.aborted) draw(frame, receivedAt);
      } catch {
        onError('浏览器无法显示解码后的设备画面。');
      } finally { frame.close(); }
    },
    error: () => onError('浏览器无法解码设备的 H.264 画面。'),
  });
  let config: Uint8Array | undefined;
  let needsKey = true;
  try {
    for await (const packet of packets(body)) {
      signal.throwIfAborted();
      if (packet.kind === 0) {
        config = packet.data;
        const options = { codec: avcCodec(config), optimizeForLatency: true };
        if (!(await VideoDecoder.isConfigSupported(options)).supported) {
          throw new Error('当前浏览器不支持此设备的 H.264 编码。请使用支持 H.264 的浏览器。');
        }
        signal.throwIfAborted();
        decoder.reset();
        arrivals.clear();
        decoder.configure(options);
        needsKey = true;
        continue;
      }
      if (!config || (needsKey && packet.kind !== 1)) continue;
      const receivedAt = performance.now();
      if (decoder.decodeQueueSize > 8) await waitForDecoder(decoder, signal);
      const key = packet.kind === 1;
      // Annex B keys must carry the parameter sets, including after rotation.
      const data = key ? new Uint8Array(config.length + packet.data.length) : packet.data;
      if (key) {
        data.set(config);
        data.set(packet.data, config.length);
      }
      // A dropped frame may never produce an output callback. Bound the timing history.
      arrivals.set(packet.timestamp, arrivals.has(packet.timestamp) ? null : receivedAt);
      if (arrivals.size > 64) arrivals.delete(arrivals.keys().next().value!);
      decoder.decode(new EncodedVideoChunk({ data, type: key ? 'key' : 'delta', timestamp: packet.timestamp }));
      needsKey = false;
    }
  } finally {
    arrivals.clear();
    if (decoder.state !== 'closed') decoder.close();
  }
}
