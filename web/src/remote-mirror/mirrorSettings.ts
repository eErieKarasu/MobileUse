export const sizeLimits = [720, 1080, 1600, 1920, 2560, 0];
export const frameRateLimits = [15, 30, 45, 60, 90, 120, 0];
export const bitRates = [2, 4, 8, 12, 16, 24, 32];

export type VideoKey = 'maxSize' | 'maxFps' | 'bitRate';
type Quality = Record<VideoKey, number> & { audio: boolean };
export type MirrorSettings = Quality & { keepActive: boolean; wakeOnConnect: boolean };
export type MirrorProfile = { settings: MirrorSettings; remember: boolean };

export const presets = {
  节能: { maxSize: 1080, maxFps: 15, bitRate: 2, audio: false },
  均衡: { maxSize: 1600, maxFps: 60, bitRate: 8, audio: true },
  高清: { maxSize: 0, maxFps: 60, bitRate: 16, audio: true },
  高帧率: { maxSize: 1920, maxFps: 120, bitRate: 24, audio: true },
};
export const defaults: MirrorSettings = { ...presets.均衡, keepActive: false, wakeOnConnect: false };

function sameQuality(a: Quality, b: Quality) {
  return a.maxSize === b.maxSize && a.maxFps === b.maxFps && a.bitRate === b.bitRate && a.audio === b.audio;
}

export function presetName(settings: MirrorSettings) {
  return Object.entries(presets).find(([, preset]) => sameQuality(settings, preset))?.[0] ?? '自定义';
}

export function sameSettings(a: MirrorSettings, b: MirrorSettings) {
  return sameQuality(a, b) && a.keepActive === b.keepActive && a.wakeOnConnect === b.wakeOnConnect;
}

export function mirrorOptions(settings: MirrorSettings, serial: string, canPlayAudio: boolean) {
  return {
    managed_control: true, expected_serial: serial, max_size: settings.maxSize, max_fps: settings.maxFps,
    video_bit_rate: settings.bitRate * 1_000_000, audio: settings.audio && canPlayAudio,
    keep_active: settings.keepActive, wake_on_connect: settings.wakeOnConnect,
  };
}

const storageKey = (serial?: string) => 'mobileuse.mirror.' + (serial ? 'device.' + serial : 'defaults');

function readProfile(serial?: string): MirrorSettings | false | null {
  try {
    const value = JSON.parse(localStorage.getItem(storageKey(serial)) ?? 'null');
    if (value === false) return false;
    if (value && sizeLimits.includes(value.maxSize) && frameRateLimits.includes(value.maxFps)
      && bitRates.includes(value.bitRate) && typeof value.audio === 'boolean'
      && typeof value.keepActive === 'boolean' && typeof value.wakeOnConnect === 'boolean') return value;
  } catch { /* Storage may be unavailable or contain an incomplete profile. */ }
  return null;
}

function legacyDefaults(): MirrorSettings {
  try {
    const size = localStorage.getItem('mobileuse.mirror.maxSize');
    const fps = localStorage.getItem('mobileuse.mirror.maxFps');
    return {
      ...defaults,
      maxSize: sizeLimits.find(value => String(value) === size) ?? defaults.maxSize,
      maxFps: frameRateLimits.find(value => String(value) === fps) ?? defaults.maxFps,
    };
  } catch { return defaults; }
}

export function savedMirrorProfile(serial?: string): MirrorProfile {
  const device = serial ? readProfile(serial) : null;
  return { settings: device || readProfile() || legacyDefaults(), remember: device !== false };
}

export function saveMirrorProfile(profile: MirrorProfile, serial?: string) {
  try {
    localStorage.setItem(storageKey(serial), JSON.stringify(serial && !profile.remember ? false : profile.settings));
    return true;
  } catch { return false; }
}
