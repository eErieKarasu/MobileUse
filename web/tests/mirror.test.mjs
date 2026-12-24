import assert from 'node:assert/strict';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { inputQueue, screenPoint } from '../src/remote-mirror/mirrorInput.ts';
import { playMirrorAudio, preparePreviewAudio } from '../src/remote-mirror/mirrorAudio.ts';
import { playMirror } from '../src/remote-mirror/mirrorVideo.ts';
import { MirrorFrameMeter } from '../src/remote-mirror/mirrorMetrics.ts';
import { defaults, mirrorOptions, presetName, presets, savedMirrorProfile, saveMirrorProfile, sameSettings } from '../src/remote-mirror/mirrorSettings.ts';
import { mirrorControlLease, openMirrorSession } from '../src/remote-mirror/api.ts';

test('handoff waits for in-flight creation and close, skipping a cancelled viewer', async t => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', (path, options) => new Promise(resolve => {
    requests.push({ path, body: JSON.parse(options.body), resolve });
  }));
  const preview = { managed_control: true, audio: false, max_size: 1080, max_fps: 30 };
  const remote = { managed_control: true, audio: true, max_size: 1080, max_fps: 30 };
  const first = new AbortController();
  const cancelled = new AbortController();
  const next = new AbortController();
  const receipt = id => Response.json({ id, serial: 'mock', control: false, audio: false });

  const opening = openMirrorSession(preview, first.signal);
  await setImmediate();
  assert.deepEqual(requests.map(r => r.body), [preview]);
  first.abort();
  const abandoned = assert.rejects(opening, { name: 'AbortError' });
  const skipped = assert.rejects(openMirrorSession(preview, cancelled.signal), { name: 'AbortError' });
  cancelled.abort();
  const connecting = openMirrorSession(remote, next.signal);
  await setImmediate();
  assert.equal(requests.length, 1);
  requests[0].resolve(receipt('first'));
  await abandoned;
  assert.equal(requests[1].path, '/api/mirror/sessions/first/close');
  await setImmediate();
  assert.equal(requests.length, 2);
  requests[1].resolve(Response.json({}));
  await skipped;
  await setImmediate();
  assert.deepEqual(requests[2].body, remote);
  requests[2].resolve(receipt('remote'));
  assert.equal((await connecting).id, 'remote');
  next.abort();
  assert.equal(requests[3].path, '/api/mirror/sessions/remote/close');
  requests[3].resolve(Response.json({}));
});

test('an occupied mirror reports the server error and allows a later retry', async t => {
  const responses = [
    Response.json({ error: '已有页面连接了镜像' }, { status: 409 }),
    Response.json({ id: 'retry', serial: 'mock', control: false, audio: false }),
    Response.json({}),
  ];
  t.mock.method(globalThis, 'fetch', async () => responses.shift());
  const options = { managed_control: true, audio: false, max_size: 720, max_fps: 15 };
  const abort = new AbortController();
  await assert.rejects(openMirrorSession(options, abort.signal), { status: 409, message: '已有页面连接了镜像' });
  assert.equal((await openMirrorSession(options, abort.signal)).id, 'retry');
  abort.abort();
  assert.equal(responses.length, 0);
});

test('return a late control grant before another visit can take control of the same stream', async t => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', (path, options) => new Promise(resolve => {
    requests.push({ path, body: JSON.parse(options.body), resolve });
  }));
  const media = new AbortController();
  const path = '/api/mirror/sessions/same';
  const acquire = mirrorControlLease(path, media.signal, assert.fail);
  const first = new AbortController();
  const opening = acquire(first.signal);
  await setImmediate();
  assert.equal(requests[0].path, path + '/control');
  first.abort();
  const abandoned = assert.rejects(opening, { name: 'AbortError' });
  const skipped = new AbortController();
  const cancelled = assert.rejects(acquire(skipped.signal), { name: 'AbortError' });
  skipped.abort();
  const next = new AbortController();
  const reopening = acquire(next.signal);
  requests[0].resolve(Response.json({ token: 'first' }));
  await abandoned;
  await setImmediate();
  assert.equal(requests.length, 2);
  assert.deepEqual([requests[1].path, requests[1].body], [path + '/release', { token: 'first' }]);
  requests[1].resolve(Response.json({}));
  await cancelled;
  await setImmediate();
  assert.equal(requests[2].path, path + '/control');
  requests[2].resolve(Response.json({ token: 'second' }));
  assert.equal(await reopening, 'second');
  next.abort();
  assert.deepEqual([requests[3].path, requests[3].body], [path + '/release', { token: 'second' }]);
  requests[3].resolve(Response.json({}));
  assert.equal(media.signal.aborted, false);
});

test('a busy device stays view-only and the next visit can acquire a fresh token', async t => {
  const requests = [];
  const responses = [Response.json({ token: null }), Response.json({ token: 'granted' })];
  t.mock.method(globalThis, 'fetch', async path => { requests.push(path); return responses.shift(); });
  const media = new AbortController();
  const acquire = mirrorControlLease('/preview', media.signal, assert.fail);
  assert.equal(await acquire(new AbortController().signal), null);
  assert.equal(await acquire(media.signal), 'granted');
  media.abort();
  assert.deepEqual(requests, ['/preview/control', '/preview/control']);
});

test('retry a lost release receipt with the same token and report an unconfirmed release', async t => {
  const bodies = [];
  const messages = [];
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    if (path.endsWith('/control')) return Response.json({ token: 'lease' });
    bodies.push(JSON.parse(options.body));
    throw new TypeError('lost release response');
  });
  const media = new AbortController();
  const acquire = mirrorControlLease('/preview', media.signal, message => { messages.push(message); media.abort(); });
  const view = new AbortController();
  assert.equal(await acquire(view.signal), 'lease');
  view.abort();
  await setImmediate();
  assert.deepEqual(bodies, [{ token: 'lease' }, { token: 'lease' }]);
  assert.equal(messages.length, 1);
  assert.ok(media.signal.aborted);
});

test('automatic and gesture playback use one context, ignoring late readiness after abort', async t => {
  let allowed = false;
  let pending;
  const contexts = [];
  class Context extends EventTarget {
    state = 'suspended';
    constructor() { super(); contexts.push(this); }
    resume() {
      if (!allowed) return new Promise(resolve => { pending = resolve; });
      this.state = 'running';
      this.dispatchEvent(new Event('statechange'));
      return Promise.resolve();
    }
    async close() { this.state = 'closed'; this.dispatchEvent(new Event('statechange')); }
  }
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'AudioContext');
  Object.defineProperty(globalThis, 'AudioContext', { configurable: true, value: Context });
  t.after(() => previous ? Object.defineProperty(globalThis, 'AudioContext', previous) : delete globalThis.AudioContext);
  const abort = new AbortController();
  const needsGesture = [];
  const audio = preparePreviewAudio(abort.signal, value => needsGesture.push(value));
  assert.equal(needsGesture.at(-1), true);
  allowed = true;
  audio.unlock();
  assert.equal(contexts.length, 1);
  assert.equal(needsGesture.at(-1), false);
  abort.abort();
  const reported = needsGesture.length;
  pending();
  await setImmediate();
  audio.unlock();
  assert.equal(audio.context.state, 'closed');
  assert.equal(needsGesture.length, reported);

  const next = new AbortController();
  const automatic = [];
  const ready = preparePreviewAudio(next.signal, value => automatic.push(value));
  assert.ok(automatic.every(value => !value));
  await ready.context.close();
  const closed = automatic.length;
  ready.unlock();
  await setImmediate();
  assert.equal(automatic.length, closed);
  next.abort();
});

test('discard suspended audio up to the next PCM block when sound is enabled', async () => {
  const played = [];
  const context = {
    state: 'suspended', currentTime: 1, destination: {},
    createBuffer(_channels, frames) {
      const samples = new Float32Array(frames);
      played.push(samples);
      return { duration: frames / 48000, getChannelData: () => samples };
    },
    createBufferSource() { return { connect() {}, start() {} }; },
  };
  let source;
  const stream = new ReadableStream({ start(controller) { source = controller; } });
  const abort = new AbortController();
  const stopped = assert.rejects(playMirrorAudio(context, stream, abort.signal), { name: 'AbortError' });
  const blockBytes = 960 * 4;
  source.enqueue(Buffer.alloc(blockBytes * 2 + 9, 0x7f));
  await setImmediate();
  assert.equal(played.length, 0);
  context.state = 'running';
  source.enqueue(Buffer.alloc(blockBytes - 9, 0x7f));
  source.enqueue(Buffer.alloc(blockBytes));
  await setImmediate();
  assert.equal(played.length, 1);
  assert.ok(played[0].every(value => value === 0));
  abort.abort();
  await stopped;
});

test('play split stereo samples continuously and keep the live audio queue bounded', async () => {
  const starts = [];
  const context = {
    state: 'running', currentTime: 2, destination: {},
    createBuffer(channels, frames, rate) {
      assert.equal(channels, 2);
      assert.equal(rate, 48000);
      const data = [new Float32Array(frames), new Float32Array(frames)];
      return { duration: frames / rate, getChannelData: index => data[index] };
    },
    createBufferSource() {
      return {
        connect(destination) { assert.equal(destination, context.destination); },
        start(time) { starts.push({ buffer: this.buffer, time }); },
      };
    },
  };
  const samples = Buffer.alloc(48000 * 4); // A second of data in one network burst.
  for (let i = 0; i < samples.length; i += 4) {
    samples.writeInt16LE(-32768, i);
    samples.writeInt16LE(16384, i + 2);
  }
  let cancelled = false;
  const stream = new ReadableStream({
    start(controller) { controller.enqueue(samples.subarray(0, 3)); controller.enqueue(samples.subarray(3)); },
    cancel() { cancelled = true; },
  });
  const abort = new AbortController();
  const playing = playMirrorAudio(context, stream, abort.signal);
  const stopped = assert.rejects(playing, { name: 'AbortError' });
  await setImmediate();
  assert.ok(starts.length >= 2);
  assert.ok(starts[0].time >= context.currentTime);
  for (const [index, { buffer, time }] of starts.entries()) {
    assert.ok(buffer.getChannelData(0).every(sample => sample === -1));
    assert.ok(buffer.getChannelData(1).every(sample => sample === 0.5));
    if (index) assert.equal(time, starts[index - 1].time + starts[index - 1].buffer.duration);
  }
  assert.ok(starts.at(-1).time + starts.at(-1).buffer.duration <= context.currentTime + 0.14);
  abort.abort();
  await stopped;
  assert.ok(cancelled);
  assert.equal(stream.locked, false);
});

test('legacy limits, default preferences, per-device overrides and opting out of persistence', t => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  t.after(() => previous ? Object.defineProperty(globalThis, 'localStorage', previous) : delete globalThis.localStorage);
  const values = new Map([['mobileuse.mirror.maxSize', '1080']]);
  const storage = { getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value) };
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: storage });

  assert.deepEqual(savedMirrorProfile().settings, { ...defaults, maxSize: 1080 });
  values.set('mobileuse.mirror.maxFps', '0');
  assert.equal(savedMirrorProfile('A').settings.maxFps, 0);
  values.set('mobileuse.mirror.maxFps', '');
  assert.equal(savedMirrorProfile('A').settings.maxFps, 60);

  const fallback = { settings: { ...defaults, ...presets.节能 }, remember: true };
  const custom = { settings: { ...defaults, maxSize: 2560, maxFps: 0, bitRate: 32, keepActive: true }, remember: true };
  assert.ok(saveMirrorProfile(fallback));
  assert.ok(saveMirrorProfile(custom, 'A'));
  assert.deepEqual(savedMirrorProfile('A'), custom);
  assert.deepEqual(savedMirrorProfile('B'), fallback);
  assert.deepEqual(savedMirrorProfile(), fallback);
  saveMirrorProfile({ ...custom, remember: false }, 'A');
  assert.deepEqual(savedMirrorProfile('A'), { ...fallback, remember: false });
  for (const bad of ['{', { ...defaults, audio: 'false' }, { ...defaults, bitRate: 3 }, { ...defaults, maxSize: '720' }]) {
    values.set('mobileuse.mirror.device.B', typeof bad === 'string' ? bad : JSON.stringify(bad));
    assert.deepEqual(savedMirrorProfile('B'), fallback);
  }
  storage.setItem = () => { throw new Error('disabled'); };
  assert.equal(saveMirrorProfile(custom, 'A'), false);
});

test('presets leave device behavior intact and translate Mbps and audio intent to session options', () => {
  for (const [name, quality] of Object.entries(presets)) {
    const settings = { ...quality, keepActive: true, wakeOnConnect: true };
    assert.equal(presetName(settings), name);
    assert.equal(presetName({ ...settings, bitRate: 32 }), '自定义');
    assert.equal(sameSettings(settings, { ...settings }), true);
    assert.equal(sameSettings(settings, { ...settings, wakeOnConnect: false }), false);
    assert.equal(mirrorOptions(settings, 'A', false).audio, false);
    assert.deepEqual(mirrorOptions(settings, 'A', true), {
      managed_control: true, expected_serial: 'A', max_size: quality.maxSize, max_fps: quality.maxFps,
      video_bit_rate: quality.bitRate * 1_000_000, audio: quality.audio, keep_active: true, wake_on_connect: true,
    });
  }
});

test('use actual elapsed time for FPS and only matched frames for mean latency', () => {
  const meter = new MirrorFrameMeter();
  assert.equal(meter.sample(50), null);
  meter.drawn(97, 100);
  meter.drawn(null, 120);
  meter.drawn(493, 500);
  assert.deepEqual(meter.sample(1600), { fps: 2, latencyMs: 5 });
  assert.deepEqual(meter.sample(2600), { fps: 0, latencyMs: null });
  meter.drawn(2700, 2700);
  assert.deepEqual(meter.sample(3600), { fps: 1, latencyMs: 0 });
});

test('map a scaled canvas to video pixels and clamp a captured drag at its edge', () => {
  const canvas = {
    width: 1080, height: 1920,
    getBoundingClientRect: () => ({ left: 200, top: 10, width: 270, height: 480 }),
  };
  assert.deepEqual(screenPoint(canvas, 335, 250), { x: 540, y: 960, width: 1080, height: 1920 });
  assert.deepEqual(screenPoint(canvas, -10, 510), { x: 0, y: 1919, width: 1080, height: 1920 });
});

test('coalesce only adjacent moves and keep down/up/back ordered', async () => {
  const received = [];
  let finish;
  const enqueue = inputQueue(input => {
    received.push(input);
    return new Promise(resolve => { finish = resolve; });
  }, assert.fail, new AbortController().signal);
  const send = (action, x) => enqueue({ action, x, y: 20, width: 160, height: 240 });
  send('down', 10);
  for (let x = 11; x <= 90; x++) send('move', x);
  send('up', 91);
  enqueue({ action: 'back' });
  assert.deepEqual(received.map(item => item.action), ['down']);
  for (let i = 0; i < 4; i++) {
    finish();
    await setImmediate();
  }
  assert.deepEqual(received.map(item => [item.action, item.x]), [
    ['down', 10], ['move', 90], ['up', 91], ['back', undefined],
  ]);
});

test('discard stale moves and releases after a server rejects the gesture', async () => {
  const received = [];
  const failures = [];
  let rejectRequest;
  const enqueue = inputQueue(event => {
    received.push(event.action);
    return new Promise((_, reject) => { rejectRequest = reject; });
  }, error => failures.push(error.message), new AbortController().signal);
  const point = { x: 20, y: 20, width: 160, height: 240 };
  enqueue({ action: 'down', ...point });
  enqueue({ action: 'move', ...point });
  enqueue({ action: 'up', ...point });
  rejectRequest(new Error('rotation'));
  await setImmediate();
  enqueue({ action: 'move', ...point });
  assert.deepEqual(received, ['down']);
  assert.deepEqual(failures, ['rotation']);
});

function packet(kind, timestamp, data) {
  const bytes = Buffer.alloc(13 + data.length);
  bytes[0] = kind;
  bytes.writeUInt32BE(data.length, 1);
  bytes.writeBigUInt64BE(BigInt(timestamp), 5);
  bytes.set(data, 13);
  return bytes;
}

function mockCodecs(t, Decoder) {
  class Chunk { constructor(options) { Object.assign(this, options); } }
  for (const [name, mock] of Object.entries({ VideoDecoder: Decoder, EncodedVideoChunk: Chunk })) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, value: mock });
    t.after(() => previous ? Object.defineProperty(globalThis, name, previous) : delete globalThis[name]);
  }
}

test('decode fragmented packets and attach updated Annex B parameters to rotation keys', async t => {
  const codecs = [];
  const chunks = [];
  class Decoder {
    state = 'unconfigured';
    decodeQueueSize = 0;
    reset() { this.state = 'unconfigured'; }
    configure(options) { codecs.push(options.codec); this.state = 'configured'; }
    decode(chunk) { chunks.push(chunk); }
    close() { this.state = 'closed'; }
    static async isConfigSupported() { return { supported: true }; }
  }
  mockCodecs(t, Decoder);
  const config = [0, 0, 0, 1, 0x67, 0x42, 0, 0x1f, 0, 0, 1, 0x68, 0xa];
  const rotation = [0, 0, 1, 0x67, 0x64, 0, 0x28, 0, 0, 1, 0x68, 0xb];
  const key = [0, 0, 1, 0x65, 1];
  const delta = [0, 0, 1, 0x41, 2];
  const data = Buffer.concat([packet(0, 0, config), packet(1, 80, key), packet(2, 115, delta),
    packet(0, 0, rotation), packet(2, 140, delta), packet(1, 160, key)]);
  const stream = new ReadableStream({
    start(controller) {
      for (let i = 0; i < data.length; i += 7) controller.enqueue(data.subarray(i, i + 7));
      controller.close();
    },
  });
  await assert.rejects(playMirror(stream, new AbortController().signal, assert.fail, assert.fail), /视频流已结束/);
  assert.deepEqual(codecs, ['avc1.42001f', 'avc1.640028']);
  assert.deepEqual(chunks.map(c => [c.timestamp, c.type, [...c.data]]), [
    [80, 'key', [...config, ...key]], [115, 'delta', delta], [160, 'key', [...rotation, ...key]],
  ]);
});

test('match local frame receipt before decoder backpressure and discard obsolete samples', async t => {
  let now = 0;
  t.mock.method(performance, 'now', () => now);
  let decoder;
  class Decoder extends EventTarget {
    decodeQueueSize = 0;
    constructor({ output }) { super(); decoder = this; this.output = output; }
    reset() {}
    configure() {}
    decode() {}
    close() {}
    static async isConfigSupported() { return { supported: true }; }
    emit(timestamp) { this.output({ timestamp, close() {} }); }
  }
  mockCodecs(t, Decoder);
  let source;
  const stream = new ReadableStream({ start(controller) { source = controller; } });
  const draws = [];
  const playing = playMirror(stream, new AbortController().signal,
    (frame, receivedAt) => draws.push([frame.timestamp, receivedAt]), assert.fail);
  const done = assert.rejects(playing, /视频流已结束/);
  const config = packet(0, 0, [0, 0, 1, 0x67, 0x42, 0, 0x1f]);
  source.enqueue(config);
  await setImmediate();

  now = 8;
  source.enqueue(packet(1, 1000, [1]));
  await setImmediate();
  decoder.decodeQueueSize = 9;
  now = 12;
  source.enqueue(packet(2, 2000, [2]));
  await setImmediate();
  now = 30;
  decoder.decodeQueueSize = 0;
  decoder.dispatchEvent(new Event('dequeue'));
  await setImmediate();
  decoder.emit(2000);
  decoder.emit(1000);
  assert.deepEqual(draws, [[2000, 12], [1000, 8]]);

  source.enqueue(packet(2, 3000, [3]));
  source.enqueue(config);
  await setImmediate();
  decoder.emit(3000);
  assert.deepEqual(draws.at(-1), [3000, null]);

  // Simulate frames that the decoder never emits.
  for (let i = 0; i < 128; i++) source.enqueue(packet(i ? 2 : 1, 5000 + i, [1]));
  await setImmediate();
  decoder.emit(5000);
  decoder.emit(5127);
  assert.deepEqual(draws.slice(-2), [[5000, null], [5127, 30]]);
  source.close();
  await done;
});
