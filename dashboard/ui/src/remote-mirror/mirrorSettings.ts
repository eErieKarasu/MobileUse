export const sizeLimits = [720, 1080, 1600, 1920, 0];
export const frameRateLimits = [15, 30, 45, 60, 90, 120, 0];

export type MirrorSettings = { maxSize: number; maxFps: number };

function readLimit(key: keyof MirrorSettings, allowed: number[], fallback: number) {
  try {
    const saved = localStorage.getItem('mobileuse.mirror.' + key);
    return allowed.find(value => String(value) === saved) ?? fallback;
  } catch { return fallback; }
}

export function savedMirrorSettings(): MirrorSettings {
  return {
    maxSize: readLimit('maxSize', sizeLimits, 1600),
    maxFps: readLimit('maxFps', frameRateLimits, 60),
  };
}

export function saveMirrorLimit(key: keyof MirrorSettings, value: number) {
  try { localStorage.setItem('mobileuse.mirror.' + key, String(value)); }
  catch { /* Changing the current session also works when storage is unavailable. */ }
}
