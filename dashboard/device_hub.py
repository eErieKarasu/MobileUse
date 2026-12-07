"""Dashboard device selection shared by mirroring, conversation and task launches."""
from __future__ import annotations

from ipaddress import ip_address
import re
from threading import RLock
from time import monotonic

import yaml

from dashboard.device_status import _device_name
from mobile.adb import DeviceError
from mobile.connection import configured_adb


class DeviceSelectionError(ValueError):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def _address(value):
    if not isinstance(value, str) or len(value) > 64:
        raise DeviceSelectionError(400, '请输入手机显示的 IP 地址和端口')
    match = re.fullmatch(r'(?:\[([0-9A-Fa-f:.]+)\]|([0-9.]+)):([0-9]{1,5})', value.strip())
    if match:
        try:
            host = ip_address(match[1] or match[2])
            port = int(match[3])
            if 1 <= port <= 65535 and not host.is_unspecified and not host.is_multicast:
                return f'[{host}]:{port}' if host.version == 6 else f'{host}:{port}'
        except ValueError:
            pass
    raise DeviceSelectionError(400, '请输入手机显示的 IP 地址和有效端口')


def _inventory(adb):
    output = adb.command('devices', '-l', targeted=False).decode(errors='replace')
    rows = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[1] not in {'device', 'offline', 'unauthorized', 'recovery', 'sideload'}:
            continue
        serial, state = parts[:2]
        fields = dict(field.split(':', 1) for field in parts[2:] if ':' in field)
        if serial.startswith('emulator-'):
            transport = 'emulator'
        elif ':' in serial or '._adb-tls-connect._tcp' in serial:
            transport = 'wifi'
        else:
            transport = 'usb'
        name = fields.get('model', '').replace('_', ' ') or serial
        rows.append(dict(serial=serial, name=name, state=state, transport=transport))
    return rows


def _device_details(adb, row):
    device = {key: row[key] for key in ('serial', 'name', 'transport')}
    device['name'] = _device_name(adb) or device['name']

    def read(*args):
        try:
            return adb.command('shell', *args).decode(errors='replace')
        except (DeviceError, OSError):
            return ''

    battery = read('dumpsys', 'battery')
    level = re.search(r'^\s*level:\s*(\d+)\s*$', battery, re.M)
    scale = re.search(r'^\s*scale:\s*(\d+)\s*$', battery, re.M)
    if level and scale and 0 <= int(level[1]) <= int(scale[1]) and int(scale[1]):
        device['battery'] = round(100 * int(level[1]) / int(scale[1]))
    status = re.search(r'^\s*status:\s*([2-5])\s*$', battery, re.M)
    if status:
        device['charging'] = status[1] == '2'
    activity = read('dumpsys', 'activity', 'activities')
    packages = set(re.findall(r'(?:topResumedActivity|mResumedActivity)[^\n]*?\s([\w.]+)/', activity))
    if len(packages) == 1:
        device['foreground'] = packages.pop()
    config = read('am', 'get-config')
    width = re.search(r'(?:^|-)sw(\d+)dp(?:-|\s|$)', config)
    if width:
        device['kind'] = 'tablet' if int(width[1]) >= 600 else 'phone'
    version = read('getprop', 'ro.build.version.release').strip()
    if re.fullmatch(r'[0-9A-Za-z][0-9A-Za-z._-]{0,31}', version) and version.lower() not in {'null', 'unknown'}:
        device['androidVersion'] = version
    # df -k returns KiB for the mounted data partition, including space used by apps.
    usage = re.search(r'^\S+\s+([0-9]{1,12})\s+([0-9]{1,12})\s+\d+\s+\d+%\s+/data\s*$',
                      read('df', '-k', '/data'), re.M)
    if usage:
        total, used = map(int, usage.groups())
        if total > 0 and 0 <= used <= total:
            device['storage'] = {'usedBytes': used * 1024, 'totalBytes': total * 1024}
    return device


class DeviceHub:
    def __init__(self, config_path, *, adb_factory=configured_adb, clock=monotonic):
        self.config = config_path
        self._adb_factory = adb_factory
        self._clock = clock
        self._lock = RLock()
        self._serial = None
        self._detached_from = None
        self._cached = None
        self._expires = 0.

    @property
    def selected(self):
        with self._lock:
            return self._serial

    @property
    def detached(self):
        with self._lock:
            return self._detached_from is not None

    def resolve(self, adb=None):
        """Pin a verified target before a consumer opens a stream or dispatches a task."""
        with self._lock:
            if self._detached_from is not None:
                raise DeviceError('已断开工作台连接，请先在主页选择设备')
            if adb is None:
                adb = self._adb_factory(self.config, timeout_limit=3)
            if self._serial:
                adb.serial = self._serial
            serial = adb.connect()
            if self._serial and self._serial != serial:
                raise DeviceError('Selected device changed')
            if not self._serial:
                self._serial = serial
                self._cached = None
            return serial

    def _remember(self, status, device, rows):
        self._cached = dict(status=status, serial=self._serial, device=device, devices=rows)
        if self._detached_from is not None:
            self._cached['detached'] = True
        self._expires = self._clock() + 3
        return self._cached

    def _snapshot(self, adb, rows):
        if self._detached_from is not None:
            return self._remember('disconnected', None, rows)
        if not self._serial:
            self._serial = adb.serial
            if not self._serial and len(rows) == 1 and rows[0]['state'] == 'device':
                self._serial = rows[0]['serial']
        if self._serial:
            row = next((item for item in rows if item['serial'] == self._serial), None)
        else:
            row = rows[0] if len(rows) == 1 else None
        status = 'disconnected'
        if not self._serial and len(rows) > 1:
            status = 'multiple'
        elif row:
            status = {'device': 'connected', 'offline': 'disconnected',
                      'unauthorized': 'unauthorized'}.get(row['state'], 'unknown')
        device = None
        if status == 'connected':
            adb.serial = row['serial']
            adb.deadline = monotonic() + 3
            device = _device_details(adb, row)
            row['name'] = device['name']
        return self._remember(status, device, rows)

    def snapshot(self):
        with self._lock:
            if self._cached is not None and self._clock() < self._expires:
                return self._cached
            try:
                adb = self._adb_factory(self.config, timeout_limit=3)
                return self._snapshot(adb, _inventory(adb))
            except (DeviceError, OSError, ValueError, yaml.YAMLError):
                return self._unavailable()

    def _unavailable(self):
        return self._remember('disconnected' if self._detached_from else 'unknown', None, [])

    def get(self):
        snapshot = self.snapshot()
        return {'status': snapshot['status'], **({'name': snapshot['device']['name']} if snapshot['device'] else {})}

    def change(self, action, body):
        with self._lock:
            if action in {'select', 'disconnect'}:
                serial = body.get('serial')
                if set(body) != {'serial'} or not isinstance(serial, str) or not 0 < len(serial) <= 256:
                    raise DeviceSelectionError(400, '请选择列表中的设备')
                if action == 'disconnect':
                    if serial != (self._serial or self._detached_from):
                        raise DeviceSelectionError(409, '当前设备已变更，请刷新后重试')
                    self._serial = None
                    self._detached_from = serial
                    return self._remember('disconnected', None, self._cached['devices'] if self._cached else [])
            else:
                required = {'address', 'code'} if action == 'pair' else {'address'}
                if set(body) != required:
                    raise DeviceSelectionError(400, '无线调试参数无效')
                address = _address(body['address'])
                if action == 'pair' and not (isinstance(body['code'], str) and re.fullmatch('[0-9]{6}', body['code'])):
                    raise DeviceSelectionError(400, '请输入手机显示的六位配对码')
            try:
                adb = self._adb_factory(self.config, timeout_limit=8)
                if action == 'pair':
                    # adb reads the short-lived secret from stdin, never argv or diagnostics.
                    output = adb.command('pair', address, targeted=False, input_data=(body['code'] + '\n').encode())
                    if b'Successfully paired to ' not in output:
                        raise DeviceSelectionError(409, '配对失败，请检查配对地址和配对码')
                    guid = re.search(rb'\[guid=([A-Za-z0-9_-]{1,180})\]', output)
                    target = guid[1].decode() + '._adb-tls-connect._tcp' if guid else None
                    try:
                        rows = _inventory(adb)
                    except (DeviceError, OSError):
                        return {**self._unavailable(), 'paired': True, 'pairConnected': False}
                    connected = any(row['serial'] == target and row['state'] == 'device' for row in rows)
                    if connected:
                        self._serial = target
                        self._detached_from = None
                    return {**self._snapshot(adb, rows), 'paired': True, 'pairConnected': connected}
                if action == 'connect':
                    output = adb.command('connect', address, targeted=False).decode(errors='replace').strip()
                    if output not in (f'connected to {address}', f'already connected to {address}'):
                        raise DeviceSelectionError(409, '连接失败，请使用无线调试首页的连接地址和端口')
                    serial = address
                rows = _inventory(adb)
                if not any(row['serial'] == serial and row['state'] == 'device' for row in rows):
                    raise DeviceSelectionError(409, '该设备尚未就绪，请检查调试授权与连接')
                self._serial = serial
                self._detached_from = None
                return self._snapshot(adb, rows)
            except DeviceSelectionError:
                raise
            except (DeviceError, OSError, ValueError, yaml.YAMLError):
                raise DeviceSelectionError(503, '无法完成设备连接，请检查本机 ADB 与手机调试设置') from None
