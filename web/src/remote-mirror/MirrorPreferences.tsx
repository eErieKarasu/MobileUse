import { createContext, useContext, useState, type ReactNode } from 'react';
import { sameSettings, savedMirrorProfile, saveMirrorProfile, type MirrorProfile, type MirrorSettings } from './mirrorSettings';

type ActiveMirror = { settings: MirrorSettings; reconnect: (settings: MirrorSettings) => void };

function usePreferences(serial: string | undefined, busy: boolean) {
  const [current, setCurrent] = useState(() => ({ serial, profile: savedMirrorProfile(serial), stored: true }));
  const [active, setActive] = useState<ActiveMirror | null>(null);
  if (current.serial !== serial) {
    setCurrent({ serial, profile: savedMirrorProfile(serial), stored: true });
  }

  function applyMode(settings: MirrorSettings) {
    if (!active || sameSettings(active.settings, settings)) return 'save';
    return busy ? 'defer' : 'reconnect';
  }

  function save(profile: MirrorProfile) {
    setCurrent({ serial, profile, stored: saveMirrorProfile(profile, serial) });
    if (applyMode(profile.settings) === 'reconnect') active?.reconnect(profile.settings);
  }

  return { ...current, save, applyMode, setActive, deferred: applyMode(current.profile.settings) !== 'save' };
}

const Preferences = createContext<ReturnType<typeof usePreferences> | null>(null);

export function MirrorPreferences({ serial, busy, children }: {
  serial?: string; busy: boolean; children: ReactNode;
}) {
  const value = usePreferences(serial, busy);
  return <Preferences.Provider value={value}>{children}</Preferences.Provider>;
}

export function useMirrorPreferences() {
  const preferences = useContext(Preferences);
  if (!preferences) throw new Error('缺少镜像设置');
  return preferences;
}
