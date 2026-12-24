import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, read } from '../shared/api';

export type Transport = 'usb' | 'wifi' | 'emulator';
type DeviceInfo = { serial: string; name: string; transport: Transport };
export type DeviceSnapshot = {
  status: 'connected' | 'disconnected' | 'unauthorized' | 'multiple' | 'unknown';
  serial: string | null;
  device: (DeviceInfo & {
    battery?: number; charging?: boolean; foreground?: string; kind?: 'phone' | 'tablet';
    androidVersion?: string; storage?: { usedBytes: number; totalBytes: number };
  }) | null;
  devices: (DeviceInfo & { state: string })[];
  detached?: boolean;
  busy?: 'chat' | 'game' | 'mirror' | null;
  paired?: boolean;
  pairConnected?: boolean;
};
export type DeviceAction = 'connect' | 'select' | 'pair' | 'disconnect';
export const transportNames: Record<Transport, string> = { usb: 'USB', wifi: '无线', emulator: '模拟器' };

export function useDevices() {
  const [snapshot, setSnapshot] = useState<DeviceSnapshot | null>(null);
  const [error, setError] = useState('');
  const [pending, setPending] = useState(false);
  const revision = useRef(0);
  const mutating = useRef(false);

  const refresh = useCallback(async (signal?: AbortSignal) => {
    if (mutating.current) return;
    const generation = ++revision.current;
    const timeout = AbortSignal.timeout(10000);
    try {
      const data = await read<DeviceSnapshot>('/api/devices', signal ? AbortSignal.any([signal, timeout]) : timeout);
      if (!signal?.aborted && generation === revision.current) {
        setSnapshot(data);
        setError('');
      }
    } catch {
      if (!signal?.aborted && generation === revision.current) {
        // Do not send commands against a selection the server can no longer verify.
        setSnapshot(previous => ({ status: 'unknown', serial: previous?.serial ?? null, device: null, devices: [], detached: previous?.detached }));
        setError('暂时无法读取设备状态，请检查服务后重试。');
      }
    }
  }, []);

  useEffect(() => {
    const abort = new AbortController();
    let timer: number;
    async function poll() {
      await refresh(abort.signal);
      if (!abort.signal.aborted) timer = window.setTimeout(poll, 4000);
    }
    void poll();
    return () => { abort.abort(); window.clearTimeout(timer); };
  }, [refresh]);

  async function perform(action: DeviceAction, body: object) {
    if (mutating.current) throw new Error('正在处理上一次连接请求。');
    mutating.current = true;
    ++revision.current;
    setPending(true);
    try {
      const response = await fetch('/api/devices/' + action, {
        method: 'POST', credentials: 'same-origin', referrerPolicy: 'same-origin',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        signal: AbortSignal.timeout(30000),
      });
      const data = await response.json();
      if (!response.ok) throw new ApiError(response.status, data.error || '连接请求失败，请重试。');
      setSnapshot(data);
      setError('');
      return data as DeviceSnapshot;
    } finally {
      mutating.current = false;
      setPending(false);
    }
  }
  return { snapshot, error, pending, perform, refresh };
}
export type Devices = ReturnType<typeof useDevices>;
