import json
import subprocess
from threading import Event, Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest

from app_automation.runs import RunRepository
from dashboard import device_hub
from dashboard.device_hub import DeviceHub, DeviceSelectionError
from dashboard.server import MonitorServer
from mobile import adb as adb_module
from mobile.adb import ADB, DeviceError
from phone_agent.conversation import ChatManager
from remote_mirror import sessions as mirror


class TestBus:
    __test__ = False

    def __init__(self, rows=(), configured=None):
        self.rows = list(rows)
        self.configured = configured
        self.calls = []
        self.time = 0
        self.android = b'14\n'
        self.storage = b'Filesystem 1K-blocks Used Available Use% Mounted on\n/dev/block/dm-4 8000 3000 5000 38% /data\n'
        self.pair_result = b'Enter pairing code: Successfully paired to 192.0.2.5:123 [guid=adb-test]\n'
        self.connect_result = b'connected to 192.0.2.5:124\n'
        self.hub = DeviceHub(None, adb_factory=self.adb, clock=lambda: self.time)

    def adb(self, *args, **kwargs):
        bus = self

        class StubADB(ADB):
            def command(self, *args, targeted=True, input_data=None):
                bus.calls.append((args, targeted, self.serial, input_data))
                if args[0] == 'devices':
                    assert not targeted
                    return ('List of devices attached\n' + '\n'.join(bus.rows)).encode()
                if args[0] in {'pair', 'connect'}:
                    assert not targeted
                    return bus.pair_result if args[0] == 'pair' else bus.connect_result
                assert targeted and self.serial and args[0] == 'shell'
                if args[1] == 'settings':
                    return f'My {self.serial}'.encode()
                if args[1:] == ('dumpsys', 'battery'):
                    return b'  status: 2\n  level: 87\n  scale: 100\n'
                if args[1:] == ('dumpsys', 'activity', 'activities'):
                    return b'mResumedActivity: ActivityRecord{fff u0 com.android.settings/.Settings}'
                if args[1:] == ('am', 'get-config'):
                    return b'config: en-rUS-ldltr-sw610dp-w1080dp'
                if args[1:] == ('getprop', 'ro.build.version.release'):
                    return bus.android
                if args[1:] == ('df', '-k', '/data'):
                    return bus.storage
                pytest.fail(f'unexpected test ADB command {args}')
        return StubADB(serial=self.configured)


@pytest.mark.parametrize(('rows', 'status'), [
    ([], 'disconnected'), (['a offline'], 'disconnected'), (['a unauthorized'], 'unauthorized'),
    (['a recovery'], 'unknown'), (['a device', 'b unauthorized'], 'multiple'),
])
def test_inventory_requires_an_unambiguous_authorized_device(rows, status):
    bus = TestBus(rows)
    result = bus.hub.snapshot()
    assert (result['status'], result['device'], result['serial']) == (status, None, None)
    assert [call[0] for call in bus.calls] == [('devices', '-l')]


def test_single_device_pins_once_and_reconnects_only_to_that_serial():
    bus = TestBus(['A device model:First_phone'])
    device = bus.hub.snapshot()['device']
    assert device == dict(serial='A', name='My A', battery=87, charging=True,
                          transport='usb', foreground='com.android.settings', kind='tablet', androidVersion='14',
                          storage={'usedBytes': 3000 * 1024, 'totalBytes': 8000 * 1024})
    assert bus.hub.snapshot()['device'] == device
    assert [call[0] for call in bus.calls].count(('shell', 'df', '-k', '/data')) == 1
    bus.rows = ['B device model:Other_phone']
    bus.time += 5
    assert bus.hub.snapshot()['status'] == 'disconnected'
    assert bus.hub.selected == 'A'
    with pytest.raises(DeviceError):
        bus.hub.resolve()

    with pytest.raises(DeviceSelectionError):
        bus.hub.change('select', {'serial': 'A'})
    assert bus.hub.change('select', {'serial': 'B'})['device']['serial'] == 'B'
    bus.rows.append('A device')
    adb = bus.adb()
    assert bus.hub.resolve(adb) == adb.serial == 'B'


def test_home_device_omits_unreadable_version_and_invalid_data_storage():
    bus = TestBus(['A device'])
    bus.android = b'Permission denied\n'
    bus.storage = b'/dev/block/dm-1 5000 3000 2000 60% /system\n/dev/block/dm-2 2000 3000 0 100% /data\n'
    result = bus.hub.snapshot()
    assert result['status'] == 'connected'
    assert 'androidVersion' not in result['device'] and 'storage' not in result['device']


@pytest.mark.parametrize('configured', [None, 'A'])
def test_workspace_disconnect_preserves_inventory_until_explicit_reselection(configured):
    bus = TestBus(['A device'], configured=configured)
    assert bus.hub.snapshot()['serial'] == 'A'
    bus.calls.clear()
    first = bus.hub.change('disconnect', {'serial': 'A'})
    assert first['status'] == 'disconnected' and first['device'] is first['serial'] is None and first['detached']
    assert first['devices'][0]['serial'] == 'A' and not bus.calls
    assert bus.hub.change('disconnect', {'serial': 'A'}) == first
    bus.time += 4
    assert bus.hub.snapshot()['detached'] and bus.hub.get()['status'] == 'disconnected'
    with pytest.raises(DeviceError):
        bus.hub.resolve()
    assert [call[0] for call in bus.calls] == [('devices', '-l')]
    assert bus.hub.change('select', {'serial': 'A'})['device']['serial'] == 'A'
    assert not bus.hub.detached and bus.hub.resolve() == 'A'


def test_slow_optional_details_share_one_deadline_and_keep_connection(monkeypatch):
    now = [100.]
    calls = []
    monkeypatch.setattr(device_hub, 'monotonic', lambda: now[0])
    monkeypatch.setattr(adb_module.time, 'monotonic', lambda: now[0])

    def run(args, **options):
        calls.append(args)
        if args[1:] == ['devices', '-l']:
            return subprocess.CompletedProcess(args, 0, b'A device model:Phone\n')
        assert args[1:4] == ['-s', 'A', 'shell'] and options['timeout'] == 3
        now[0] += options['timeout']
        raise subprocess.TimeoutExpired(args, options['timeout'])

    monkeypatch.setattr(subprocess, 'run', run)
    hub = DeviceHub(None, adb_factory=lambda *args, **kwargs: ADB(), clock=lambda: now[0])
    snapshot = hub.snapshot()
    assert snapshot['status'] == 'connected' and snapshot['device']['name'] == 'Phone'
    assert 'battery' not in snapshot['device'] and 'foreground' not in snapshot['device']
    assert len(calls) == 2 and now[0] == 103.


def test_selection_overrides_config_and_unavailable_selected_target_is_preserved():
    bus = TestBus(['A device model:A', 'B unauthorized model:B'], configured='C')
    assert bus.hub.snapshot()['status'] == 'disconnected'
    with pytest.raises(DeviceSelectionError):
        bus.hub.change('select', {'serial': 'B'})
    assert bus.hub.selected == 'C'
    assert bus.hub.change('select', {'serial': 'A'})['status'] == 'connected'
    assert bus.hub.resolve() == 'A'


@pytest.mark.parametrize(('action', 'body'), [
    ('pair', {'address': '192.0.2.5:123', 'code': '12'}),
    ('pair', {'address': '192.0.2.5:123', 'code': '１２３４５６'}),
    ('connect', {'address': 'test.invalid:33'}),
    ('connect', {'address': 'http://192.0.2.1:123'}),
    ('connect', {'address': '192.0.2.1:0'}),
    ('connect', {'address': '192.0.2.1:65536'}),
    ('connect', {'address': '192.0.2.1:12;whoami'}),
])
def test_invalid_wireless_requests_do_not_invoke_adb(action, body):
    bus = TestBus()
    with pytest.raises(DeviceSelectionError) as exc:
        bus.hub.change(action, body)
    assert exc.value.status == 400 and not bus.calls


def test_pairing_waits_for_exact_advertised_identity_and_never_puts_code_in_argv():
    bus = TestBus(['USB device'])
    assert bus.hub.snapshot()['serial'] == 'USB'
    bus.calls.clear()
    bus.rows.append('other._adb-tls-connect._tcp device')
    body = {'address': '192.0.2.5:123', 'code': '042759'}
    result = bus.hub.change('pair', body)
    assert result['paired'] and not result['pairConnected']
    assert result['device']['serial'] == result['serial'] == 'USB'
    assert bus.calls[0] == (('pair', '192.0.2.5:123'), False, None, b'042759\n')
    assert body['code'] not in str([call[0] for call in bus.calls]) + str(result)
    bus.rows.append('adb-test._adb-tls-connect._tcp device')
    bus.time += 5
    assert bus.hub.snapshot()['serial'] == 'USB'
    online = bus.hub.change('pair', body)
    assert online['pairConnected'] and online['device']['transport'] == 'wifi'
    assert online['serial'] == 'adb-test._adb-tls-connect._tcp'
    bus.pair_result = b'Failed to pair 042759'
    with pytest.raises(DeviceSelectionError) as error:
        bus.hub.change('pair', body)
    assert body['code'] not in str(error.value)


def test_explicit_wireless_connect_verifies_adb_result_and_the_registered_endpoint():
    bus = TestBus(['USB device'])
    assert bus.hub.snapshot()['serial'] == 'USB'
    body = {'address': '192.0.2.5:124'}
    with pytest.raises(DeviceSelectionError):
        bus.hub.change('connect', body)
    assert bus.hub.selected == 'USB'
    bus.rows.append('192.0.2.5:124 device')
    bus.connect_result = b'failed to connect'
    with pytest.raises(DeviceSelectionError):
        bus.hub.change('connect', body)
    bus.connect_result = b'already connected to 192.0.2.5:124\n'
    assert bus.hub.change('connect', body)['device']['serial'] == '192.0.2.5:124'


@pytest.fixture
def device_server(tmp_path, monkeypatch):
    bus = TestBus(['A device', 'B device'])
    server = MonitorServer(('127.0.0.1', 0), RunRepository(tmp_path / 'logs'), tmp_path, device_hub=bus.hub)
    monkeypatch.setattr(mirror, 'configured_adb', bus.adb)
    class Stream:
        audio_available = False
        closed = False
        def close(self):
            self.closed = True
    stream = Stream()
    monkeypatch.setattr(mirror.ScrcpyStream, 'open', lambda *args, **kwargs: stream)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'

    def call(route, body=None, origin=base):
        request = Request(base + route, data=json.dumps(body).encode() if body is not None else None,
                          headers={'Origin': origin, 'Content-Type': 'application/json'})
        with urlopen(request, timeout=2) as response:
            return json.load(response)

    try:
        yield server, bus, stream, call
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_http_switch_closes_old_view_but_rejects_switch_while_controlling(device_server):
    _, bus, stream, call = device_server
    assert call('/api/devices')['status'] == 'multiple'
    with pytest.raises(HTTPError) as forbidden:
        call('/api/devices/select', {'serial': 'A'}, origin='http://outside.invalid')
    assert forbidden.value.code == 403 and bus.hub.selected is None
    call('/api/devices/select', {'serial': 'A'})
    session = call('/api/mirror/sessions', {'view_only': True})
    assert session['serial'] == 'A'
    call('/api/devices/select', {'serial': 'B'})
    assert stream.closed
    for route, body in [
        ('/api/mirror/sessions', {'expected_serial': 'A'}),
        ('/api/chat/messages', {'request_id': str(uuid4()), 'text': '测试', 'expected_serial': 'A'}),
    ]:
        with pytest.raises(HTTPError) as stale:
            call(route, body)
        assert stale.value.code == 409
    assert call('/api/mirror/sessions', {})['serial'] == 'B'
    assert call('/api/devices')['busy'] == 'mirror'
    with pytest.raises(HTTPError) as busy:
        call('/api/devices/select', {'serial': 'A'})
    assert busy.value.code == 409 and bus.hub.selected == 'B'


def test_workspace_disconnect_rejects_stale_device_and_closes_readonly_mirror(device_server):
    _, bus, stream, call = device_server
    call('/api/devices/select', {'serial': 'A'})
    call('/api/mirror/sessions', {'view_only': True, 'expected_serial': 'A'})
    with pytest.raises(HTTPError) as stale:
        call('/api/devices/disconnect', {'serial': 'B'})
    assert stale.value.code == 409 and not stream.closed and bus.hub.selected == 'A'
    result = call('/api/devices/disconnect', {'serial': 'A'})
    assert stream.closed and result['detached'] and result['busy'] is None
    for route, body in [('/api/mirror/sessions', {'expected_serial': 'A'}),
                        ('/api/chat/messages', {'request_id': str(uuid4()), 'text': '测试', 'expected_serial': 'A'})]:
        with pytest.raises(HTTPError) as detached:
            call(route, body)
        assert detached.value.code == 409
    assert call('/api/devices/select', {'serial': 'A'})['status'] == 'connected'


@pytest.mark.parametrize('operation', ['chat', 'game'])
def test_running_task_reserves_mirror_input_before_worker_obtains_lease(device_server, tmp_path, operation):
    server, _, _, call = device_server
    call('/api/devices/select', {'serial': 'B'})
    release = Event()
    targets = []

    def run(config, goal, history, control, publish, *, expected_serial, **options):
        targets.append(expected_serial)
        release.wait(5)
        return dict(status='completed', reason='模拟操作完成')

    class AdmittedGame:
        running = False
        def start(self, payload):
            self.running = True
            return {'status': 'starting'}
        def active(self):
            return self.running

    try:
        if operation == 'chat':
            server.chat = ChatManager(tmp_path / 'config', run=run)
            assert call('/api/chat/messages', {'request_id': str(uuid4()), 'text': '测试'})['status'] == 'running'
        else:
            server.launcher = AdmittedGame()
            assert call('/api/launches', {})['status'] == 'starting'
        assert call('/api/devices')['busy'] == operation
        legacy = call('/api/mirror/sessions', {})
        assert legacy['serial'] == 'B' and not legacy['control']
        call(f'/api/mirror/sessions/{legacy["id"]}/close', {})
        managed = call('/api/mirror/sessions', {'managed_control': True})
        assert call(f'/api/mirror/sessions/{managed["id"]}/control', {})['token'] is None
        with pytest.raises(HTTPError) as busy:
            call('/api/devices/select', {'serial': 'A'})
        assert busy.value.code == 409
        with pytest.raises(HTTPError) as busy:
            call('/api/devices/disconnect', {'serial': 'B'})
        assert busy.value.code == 409 and not server.devices.detached
        if operation == 'chat':
            assert targets == ['B']
    finally:
        release.set()
