import type { DeviceSnapshot } from './useDevices';

const labels = {
  checking: '正在检测设备',
  connected: '设备已连接',
  disconnected: '设备未连接',
  unauthorized: '设备待授权',
  multiple: '请选择设备',
  unknown: '设备状态未知',
};

export function DeviceStatus({ snapshot }: { snapshot: DeviceSnapshot | null }) {
  const status = snapshot?.status ?? 'checking';
  const name = snapshot?.device?.name;
  return <span className="device-state" data-status={status} role="status">
    <i aria-hidden="true"/><span>{labels[status]}</span>
    {name && <bdi className="device-name" title={name}>{name}</bdi>}
  </span>;
}
