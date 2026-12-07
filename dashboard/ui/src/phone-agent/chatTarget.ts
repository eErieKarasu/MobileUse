type Box = [number, number, number, number];

export type ChatTarget = {
  serial: string; width: number; height: number; x: number; y: number;
  bounds: Box | null; region: Box; sample: string; expires_at: number;
};

// The screencap and the scrcpy stream run on different clocks. Sample the
// decoded video without modifying the displayed canvas or assuming frame order.
let sampler: CanvasRenderingContext2D | null = null;

export function matchesChatTarget(target: ChatTarget, canvas: HTMLCanvasElement, serial?: string | null) {
  if (serial !== target.serial || Date.now() >= target.expires_at || !canvas.width || !canvas.height) return false;
  const scaleX = canvas.width / target.width;
  const scaleY = canvas.height / target.height;
  // scrcpy rounds encoded dimensions to codec alignment.
  if (Math.abs(canvas.width - target.width * scaleY) > 8) return false;
  if (!sampler) {
    const surface = document.createElement('canvas');
    surface.width = 32;
    surface.height = 16;
    sampler = surface.getContext('2d', { willReadFrequently: true });
    if (!sampler) return false;
    sampler.imageSmoothingQuality = 'high';
  }
  const [l, t, r, b] = target.region;
  sampler.drawImage(canvas, 0, 0, 16, 16);
  sampler.drawImage(canvas, l * scaleX, t * scaleY, (r - l) * scaleX, (b - t) * scaleY, 16, 0, 16, 16);
  const pixels = sampler.getImageData(0, 0, 32, 16).data;
  const reference = atob(target.sample);
  if (reference.length !== 2 * 16 * 16 * 3) return false;
  // Compare small blocks. A changed label near the tap is easy to miss in a
  // full-frame mean, especially on a white Android settings screen.
  const blockErrors = new Uint32Array(32);
  for (let y = 0; y < 16; y++) {
    for (let x = 0; x < 32; x++) {
      const patchOffset = x < 16 ? 0 : 256;
      const source = (patchOffset + y * 16 + x % 16) * 3;
      const actual = (y * 32 + x) * 4;
      const block = Math.floor(y / 4) * 8 + Math.floor(x / 4);
      for (let c = 0; c < 3; c++) {
        blockErrors[block] += Math.abs(reference.charCodeAt(source + c) - pixels[actual + c]);
      }
    }
  }
  return blockErrors.every(error => error <= 4 * 4 * 3 * 16);
}
