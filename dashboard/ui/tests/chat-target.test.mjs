import assert from 'node:assert/strict';
import test from 'node:test';
import { matchesChatTarget } from '../src/phone-agent/chatTarget.ts';

test('show a tap only on the same device, page and local target, before its expiry', t => {
  const pixels = new Uint8ClampedArray(32 * 16 * 4).fill(240);
  const sampler = { drawImage() {}, getImageData: () => ({ data: pixels }) };
  globalThis.document = { createElement: () => ({ getContext: () => sampler }) };
  t.after(() => { delete globalThis.document; });
  const page = Buffer.alloc(16 * 16 * 3, 240);
  const reference = { width: 600, height: 1000, serial: 'A', region: [10, 30, 100, 120],
    expires_at: Date.now() + 5000, sample: Buffer.concat([page, page]).toString('base64') };
  const scaledVideo = { width: 300, height: 500 };
  assert.ok(matchesChatTarget(reference, scaledVideo, 'A'));
  assert.equal(matchesChatTarget(reference, scaledVideo, 'B'), false);
  assert.equal(matchesChatTarget(reference, { width: 500, height: 300 }, 'A'), false);
  assert.equal(matchesChatTarget({ ...reference, expires_at: 0 }, scaledVideo, 'A'), false);
  // Only the target patch changed. A global average would still match this frame.
  for (let y = 0; y < 4; y++) pixels.fill(16, (y * 32 + 16) * 4, (y * 32 + 20) * 4);
  assert.equal(matchesChatTarget(reference, scaledVideo, 'A'), false);
});
