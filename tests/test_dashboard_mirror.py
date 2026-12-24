import json
from http.client import RemoteDisconnected
from threading import Event, Thread
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from app_automation.runs import RunRepository
from dashboard.server import MonitorHandler, MonitorServer
from mobile.adb import DeviceError
from mobile.control import DeviceControlBusy
from remote_mirror import sessions as mirror


class FakeStream:
    def __init__(self, events):
        self.events = events
        self.closed = Event()
        self.audio_available = True
        self.audio_closed = Event()

    def frames(self):
        yield b'video'
        self.closed.wait(4)

    def audio_chunks(self):
        yield b'\x00\x01\x02\x03'
        self.audio_closed.wait(4)

    def close_audio(self):
        self.audio_available = False
        self.audio_closed.set()

    def touch(self, *args):
        self.events.append(args)

    def back(self):
        self.events.append('back')

    def home(self):
        self.events.append('home')

    def recents(self):
        self.events.append('recents')

    def wake(self):
        self.events.append('wake')

    def rotate(self):
        self.events.append('rotate')

    def text(self, value, *, select_all=False):
        self.events.append(('replace' if select_all else 'text', value))

    def reboot(self):
        self.events.append('reboot')

    def cancel_touch(self):
        self.events.append('cancel')

    def close(self):
        self.close_audio()
        self.events.append('stream closed')
        self.closed.set()


@pytest.fixture
def harness(monkeypatch, tmp_path):
    events = []
    monitor = MonitorServer(('127.0.0.1', 0), RunRepository(tmp_path), tmp_path)
    stream = FakeStream(events)
    monkeypatch.setattr(mirror, 'configured_adb', lambda _: SimpleNamespace(connect=lambda: 'mock-serial'))
    monkeypatch.setattr(mirror, 'acquire_device_control', lambda serial: SimpleNamespace(
        close=lambda: events.append('lease released')))

    def open_stream(adb, control, max_size, *, max_fps, audio, video_bit_rate, keep_active):
        stream.control = control
        stream.max_size = max_size
        stream.max_fps = max_fps
        stream.video_bit_rate = video_bit_rate
        stream.keep_active = keep_active
        stream.audio_available = audio
        return stream

    monkeypatch.setattr(mirror.ScrcpyStream, 'open', open_stream)
    thread = Thread(target=monitor.serve_forever, daemon=True)
    thread.start()
    yield monitor, stream, events
    monitor.shutdown()
    monitor.server_close()
    thread.join(2)


def touch(action):
    return dict(action=action, x=100, y=50, width=200, height=120)


def test_chat_pastes_only_into_the_matching_managed_mirror(harness, monkeypatch):
    monitor, stream, events = harness
    manager = monitor.mirror
    session = manager.start(managed_control=True)
    assert not manager.type_chat_text('mock-serial', '未连接')
    manager.attach(session['id'])
    assert not manager.type_chat_text('different-device', '其他设备')
    token = manager.acquire_control(session['id'])
    assert not manager.type_chat_text('mock-serial', '手动控制中')
    manager.release_control(session['id'], token)
    assert manager.type_chat_text('mock-serial', '自动休眠')
    assert [event for event in events if isinstance(event, tuple)] == [('text', '自动休眠')]

    def failed_write(value):
        raise OSError('simulated socket failure')

    monkeypatch.setattr(stream, 'text', failed_write)
    with pytest.raises(DeviceError, match='未确认'):
        manager.type_chat_text('mock-serial', '结果未知')
    assert stream.closed.is_set()


def test_search_replacement_stays_bound_to_the_attached_mirror(harness):
    monitor, _, events = harness
    manager = monitor.mirror
    session = manager.start(managed_control=True)
    assert manager.prepare_chat_replacement('mock-serial') is None
    manager.attach(session['id'])
    assert manager.prepare_chat_replacement('other-serial') is None
    replace = manager.prepare_chat_replacement('mock-serial')
    replace('目标词')
    token = manager.acquire_control(session['id'])
    with pytest.raises(DeviceError):
        replace('手动控制中')
    manager.release_control(session['id'], token)
    manager.close(session['id'])
    next_session = manager.start(managed_control=True)
    manager.attach(next_session['id'])
    with pytest.raises(DeviceError):
        replace('会话已更换')
    assert [event for event in events if isinstance(event, tuple)] == [('replace', '目标词')]


@pytest.fixture
def post(harness):
    base = f'http://127.0.0.1:{harness[0].server_port}'

    def request_json(route, body, origin=base):
        headers = {'Content-Type': 'application/json', 'Origin': origin}
        request = Request(base + route, data=json.dumps(body).encode(), headers=headers)
        with urlopen(request, timeout=2) as response:
            return json.load(response)

    return request_json


def test_resolution_request_validates_options_and_matches_device_before_streaming(harness, post, monkeypatch):
    _, stream, _ = harness
    path = '/api/mirror/sessions'
    with monkeypatch.context() as mock:
        mock.setattr(mirror, 'configured_adb', lambda _: pytest.fail('invalid request accessed ADB'))
        invalid = [{'max_size': value} for value in (False, True, 1080.0, '720', None, [], -1, 999)]
        invalid.extend({'video_bit_rate': value} for value in (True, 8e6, '8000000', None, [], 0, 8, 9_000_000))
        for key in ('keep_active', 'wake_on_connect'):
            invalid.extend({key: value} for value in (0, 1, 'true', None))
            invalid.append({key: True, 'view_only': True})
        invalid.extend({'audio': value} for value in (0, 1, None, 'false'))
        invalid.extend({'view_only': value} for value in (0, 1, None, 'false'))
        invalid.extend({'managed_control': value} for value in (0, 1, None, 'false'))
        invalid.append({'managed_control': True, 'view_only': True})
        invalid.extend([{'serial': 'other'}, {'expected_serial': None}, {'expected_serial': ' '}])
        for body in invalid:
            with pytest.raises(HTTPError) as error:
                post(path, body)
            assert error.value.code == 400
    with monkeypatch.context() as mock:
        mock.setattr(mirror, 'acquire_device_control', lambda _: pytest.fail('device changed before control'))
        mock.setattr(mirror.ScrcpyStream, 'open', lambda *args: pytest.fail('device changed before scrcpy'))
        with pytest.raises(HTTPError) as error:
            post(path, {'max_size': 1080, 'expected_serial': 'previous-device'})
        assert error.value.code == 409
        assert json.load(error.value) == {'error': '连接的设备已变更，请重新连接镜像'}
    for size in (0, 720, 1080, 1600, 1920, 2560):
        session = post(path, {'max_size': size, 'expected_serial': 'mock-serial'})
        assert stream.max_size == size
        post(f"{path}/{session['id']}/close", {})


def test_mirror_preferences_wake_under_temporary_lease(harness, post):
    monitor, stream, events = harness
    path = '/api/mirror/sessions'
    for rate in (2, 4, 8, 12, 16, 24, 32):
        session = post(path, dict(max_size=2560, max_fps=120, video_bit_rate=rate * 1_000_000, audio=False,
                                  managed_control=True, keep_active=True, wake_on_connect=True))
        assert stream.video_bit_rate == rate * 1_000_000 and stream.keep_active
        assert not session['control'] and not session['audio'] and not session['wake_skipped']
        assert events == ['wake', 'lease released']
        assert not monitor.mirror.controls_device()
        assert monitor.mirror.acquire_control(session['id'])
        post(f"{path}/{session['id']}/close", {})
        events.clear()


def test_wake_does_not_override_busy_device(harness, monkeypatch):
    monitor, stream, events = harness

    def busy(serial):
        raise DeviceControlBusy()

    monkeypatch.setattr(mirror, 'acquire_device_control', busy)
    for operation in (None, 'chat', 'game'):
        monkeypatch.setattr(monitor.mirror, '_operation_busy', lambda: operation)
        session = monitor.mirror.start(managed_control=True, wake_on_connect=True)
        assert session['wake_skipped'] and not session['control']
        monitor.mirror.close(session['id'])
    assert 'wake' not in events


def test_wake_failure_closes_stream_and_releases_input_without_retry(harness, monkeypatch):
    monitor, stream, events = harness

    def fail():
        events.append('wake attempted')
        raise OSError()

    monkeypatch.setattr(stream, 'wake', fail)
    with pytest.raises(mirror.MirrorError, match='唤醒'):
        monitor.mirror.start(managed_control=True, wake_on_connect=True)
    assert events == ['wake attempted', 'stream closed', 'lease released']


def test_click_drag_back_and_disconnect_over_http(harness, post):
    monitor, stream, events = harness
    base = f'http://127.0.0.1:{monitor.server_port}'
    path = '/api/mirror/sessions'
    with pytest.raises(HTTPError) as error:
        post(path, {}, origin='http://untrusted.invalid')
    assert error.value.code == 403
    session = post(path, {})
    assert session['control'] and session['serial'] == 'mock-serial'
    assert stream.max_size == 1600
    assert stream.video_bit_rate == 8_000_000 and not stream.keep_active
    assert stream.max_fps == 60
    with pytest.raises(HTTPError) as error:
        post(path, {})
    assert error.value.code == 409
    path += '/' + session['id']
    with urlopen(base + path + '/video', timeout=3) as video:
        assert video.read(5) == b'video'
        endpoint = path + '/input'
        with pytest.raises(HTTPError) as error:
            post(endpoint, {'action': 'back'}, origin='null')
        assert error.value.code == 403
        for body, code in [(dict(touch('down'), x=True), 400), (dict(touch('down'), y=120), 400),
                           ({'action': 'home', 'extra': True}, 400), ({'action': 'close'}, 400),
                           ({'action': 'reboot', 'serial': 'other'}, 400), ({'action': []}, 400),
                           ({'action': 'text', 'text': ''}, 400), ({'action': 'text', 'text': 3}, 400),
                           ({'action': 'text', 'text': '\ud800'}, 400), ({'action': 'text', 'text': '\0'}, 400),
                           ({'action': 'text', 'text': '字' * 1366}, 413)]:
            with pytest.raises(HTTPError) as error:
                post(endpoint, body)
            assert error.value.code == code
        for action in ('down', 'up', 'down', 'move', 'up'):
            post(endpoint, touch(action))
        for action in ('back', 'home', 'recents', 'rotate'):
            post(endpoint, {'action': action})
        # This Unicode text fits the input limit even though its JSON spelling is larger.
        message = ' 测试🎮\n' + 'a' * (4096 - len(' 测试🎮\n'.encode()))
        post(endpoint, {'action': 'text', 'text': message})
        post(endpoint, touch('down'))
        # Closing the video while the device is idle also closes its controller.
    assert stream.closed.wait(2)
    post(path + '/close', {})
    assert events == [(key, 100, 50, 200, 120) for key in ('down', 'up', 'down', 'move', 'up')] + [
        'back', 'home', 'recents', 'rotate', ('text', message), ('down', 100, 50, 200, 120),
        'stream closed', 'lease released']
    with pytest.raises(HTTPError) as error:
        post(endpoint, {'action': 'back'})
    assert error.value.code == 404


@pytest.mark.parametrize('audio_enabled', [False, True])
def test_view_only_session_streams_without_acquiring_control(harness, post, monkeypatch, audio_enabled):
    monitor, stream, events = harness
    monkeypatch.setattr(mirror, 'acquire_device_control', lambda _: pytest.fail('viewer requested device control'))
    session = post('/api/mirror/sessions', {'view_only': True, 'audio': audio_enabled})
    assert session['control'] is False and stream.control is False
    assert session['audio'] is audio_enabled
    path = f"/api/mirror/sessions/{session['id']}"
    endpoint = f'http://127.0.0.1:{monitor.server_port}{path}'
    with pytest.raises(HTTPError) as error:
        post(path + '/control', {})
    assert error.value.code == 403
    with pytest.raises(HTTPError) as error:
        post(path + '/input', {'action': 'wake'})
    assert error.value.code == 403
    with urlopen(endpoint + '/video', timeout=2) as video:
        assert video.read(5) == b'video'
        if audio_enabled:
            with urlopen(endpoint + '/audio', timeout=2) as audio:
                assert audio.read(4) == b'\x00\x01\x02\x03'
        for body in (touch('down'), {'action': 'text', 'text': '测试'}, {'action': 'reboot'}):
            with pytest.raises(HTTPError) as error:
                post(path + '/input', body)
            assert error.value.code == 403
    assert stream.closed.wait(2)
    assert events == ['stream closed']
    assert monitor.mirror.activities() == []


def test_managed_control_changes_lease_without_interrupting_media(harness, post, monkeypatch):
    monitor, stream, events = harness
    busy = True
    now = [1000.]
    monkeypatch.setattr(mirror, 'time', lambda: now[0])

    def acquire(serial):
        assert serial == 'mock-serial'
        events.append('lease requested')
        if busy:
            raise DeviceControlBusy()
        return SimpleNamespace(close=lambda: events.append('lease released'))

    monkeypatch.setattr(mirror, 'acquire_device_control', acquire)
    session = post('/api/mirror/sessions', {'managed_control': True})
    assert stream.control is True and session['control'] is False and session['audio'] is True
    assert 'token' not in session and events == []
    path = f"/api/mirror/sessions/{session['id']}"
    endpoint = f'http://127.0.0.1:{monitor.server_port}{path}'
    with (urlopen(endpoint + '/video', timeout=2) as video, urlopen(endpoint + '/audio', timeout=2) as audio):
        assert video.read(5) == b'video' and audio.read(4) == b'\x00\x01\x02\x03'
        for action, body in [('control', {}), ('release', {'token': 'old'})]:
            with pytest.raises(HTTPError) as error:
                post(path + '/' + action, body, origin='http://untrusted.invalid')
            assert error.value.code == 403
        for body in ({'action': 'wake'}, {'action': 'reboot', 'control_token': None}):
            with pytest.raises(HTTPError) as error:
                post(path + '/input', body)
            assert error.value.code == 403
        assert post(path + '/control', {}) == {'token': None}
        busy = False
        first = post(path + '/control', {})['token']
        assert isinstance(first, str) and first
        assert post(path + '/control', {}) == {'token': None}
        assert post(path + '/input', dict(touch('down'), control_token=first)) == {}
        now[0] += 72
        assert post(path + '/release', {'token': first}) == {}
        assert post(path + '/release', {'token': first}) == {}
        assert events == ['lease requested', 'lease requested', ('down', 100, 50, 200, 120), 'cancel', 'lease released']
        second = post(path + '/control', {})['token']
        now[0] += 18
        assert isinstance(second, str) and second != first
        assert post(path + '/release', {'token': first}) == {}
        for stale in (first, None, '', [], '过期'):
            with pytest.raises(HTTPError) as error:
                post(path + '/input', {'action': 'reboot', 'control_token': stale})
            assert error.value.code == 403
        assert post(path + '/input', {'action': 'back', 'control_token': second}) == {}
        assert not stream.closed.is_set() and not stream.audio_closed.is_set()
    assert stream.closed.wait(2)
    # Wait for the disconnect handler to finish closing the stream and its lease.
    assert post(path + '/release', {'token': second}) == {}
    assert events[-4:] == ['lease requested', 'back', 'stream closed', 'lease released']
    with urlopen(f'http://127.0.0.1:{monitor.server_port}/api/home/activity?serial=mock-serial&limit=1', timeout=2) as resp:
        limited = json.load(resp)
    assert limited['active'] is None and limited['has_more']
    visits = monitor.mirror.activities()
    assert len(visits) == 2 and limited['recent'] == visits[-1:]
    assert [row['updated_at'] - row['started_at'] for row in visits] == [72, 18]
    assert all(row['kind'] == 'mirror' and row['status'] == 'finished' for row in visits)


@pytest.mark.parametrize('ending', ['shutdown', 'input_failure', 'cancel_failure'])
def test_managed_control_releases_lease_after_stream_on_failure_or_shutdown(harness, monkeypatch, ending):
    monitor, stream, events = harness
    manager = monitor.mirror
    session_id = manager.start(managed_control=True)['id']
    manager.attach(session_id)
    token = manager.acquire_control(session_id)

    def disconnected():
        raise OSError('device disconnected')

    if ending == 'shutdown':
        manager.shutdown()
    elif ending == 'input_failure':
        monkeypatch.setattr(stream, 'back', disconnected)
        with pytest.raises(mirror.MirrorError) as error:
            manager.input(session_id, {'action': 'back', 'control_token': token})
        assert error.value.status == 503
    else:
        manager.input(session_id, dict(touch('down'), control_token=token))
        monkeypatch.setattr(stream, 'cancel_touch', disconnected)
        with pytest.raises(mirror.MirrorError) as error:
            manager.release_control(session_id, token)
        assert error.value.status == 503
    manager.release_control(session_id, token)
    assert events[-2:] == ['stream closed', 'lease released']
    assert events.count('lease released') == 1


def test_failed_grant_response_returns_lease_and_keeps_playing(harness, post, monkeypatch):
    monitor, stream, events = harness
    session_id = monitor.mirror.start(managed_control=True)['id']
    monitor.mirror.attach(session_id)
    path = f'/api/mirror/sessions/{session_id}/control'

    def lost_response(self, status, payload):
        assert status == 200 and payload['token']
        raise ConnectionResetError()

    with monkeypatch.context() as mock:
        mock.setattr(MonitorHandler, 'respond', lost_response)
        with pytest.raises(RemoteDisconnected):
            post(path, {})
    assert post(path, {})['token']
    assert events == ['cancel', 'lease released']
    assert not stream.closed.is_set()


def test_busy_device_opens_scrcpy_without_input(harness, monkeypatch):
    monitor, stream, events = harness

    def busy(serial):
        raise DeviceControlBusy()

    def open_stream(adb, control, max_size, *, max_fps, audio, video_bit_rate, keep_active):
        assert not control
        assert max_size == 0
        assert max_fps == 15
        return stream

    monkeypatch.setattr(mirror, 'acquire_device_control', busy)
    monkeypatch.setattr(mirror.ScrcpyStream, 'open', open_stream)
    session = monitor.mirror.start(max_size=0, expected_serial='mock-serial', max_fps=15)
    assert not session['control']
    monitor.mirror.attach(session['id'])
    for action in ('back', 'home', 'recents', 'wake', 'rotate', 'reboot', 'text'):
        with pytest.raises(mirror.MirrorError) as error:
            body = {'action': 'text', 'text': '测试'} if action == 'text' else {'action': action}
            monitor.mirror.input(session['id'], body)
        assert error.value.status == 403
    monitor.mirror.shutdown()
    assert events == ['stream closed']


def test_audio_stream_rejects_duplicate_readers_and_can_disconnect_without_video(harness, post):
    monitor, stream, events = harness
    base = f'http://127.0.0.1:{monitor.server_port}'
    session = post('/api/mirror/sessions', {})
    assert session['audio'] is True
    path = f"/api/mirror/sessions/{session['id']}"
    endpoint = base + path + '/audio'
    with pytest.raises(HTTPError) as error:
        urlopen(Request(endpoint, headers={'Origin': 'http://untrusted.invalid'}), timeout=2)
    assert error.value.code == 403

    # Either browser fetch may attach first.
    with urlopen(endpoint, timeout=2) as audio:
        assert audio.headers.get_content_type() == 'application/octet-stream'
        assert audio.read(4) == b'\x00\x01\x02\x03'
        with pytest.raises(HTTPError) as error:
            urlopen(endpoint, timeout=2)
        assert error.value.code == 409
    assert stream.audio_closed.wait(2)
    assert not stream.closed.is_set()
    with urlopen(base + path + '/video', timeout=2) as video:
        assert video.read(5) == b'video'
        post(path + '/input', {'action': 'home'})
        assert events == ['home']
    assert stream.closed.wait(2)
    with pytest.raises(HTTPError) as error:
        urlopen(endpoint, timeout=2)
    assert error.value.code == 404


def test_audio_alone_does_not_keep_unwatched_session_alive(harness, post):
    monitor, _, _ = harness
    session_id = post('/api/mirror/sessions', {})['id']
    endpoint = f'http://127.0.0.1:{monitor.server_port}/api/mirror/sessions/{session_id}/audio'
    with urlopen(endpoint, timeout=2) as audio:
        assert audio.read(4)
        monitor.mirror._expire_unattached(session_id)
        assert audio.read() == b''


@pytest.mark.parametrize('audio_attached', [False, True])
def test_video_attachment_deadline_releases_only_unclaimed_audio(harness, monkeypatch, audio_attached):
    monitor, stream, events = harness
    timers = []
    monkeypatch.setattr(mirror.Timer, 'start', lambda timer: timers.append(timer))
    manager = monitor.mirror
    session_id = manager.start()['id']
    manager.attach(session_id)
    if audio_attached:
        manager.attach_audio(session_id)
    # Run the actual timer's cancellation and callback logic, without a wall-clock wait.
    timer, = timers
    timer.interval = 0
    timer.run()
    assert stream.audio_available is audio_attached
    assert not stream.closed.is_set()
    manager.input(session_id, {'action': 'home'})
    assert events == ['home']


def test_audio_can_be_disabled_without_interrupting_video(harness, post):
    monitor, _, _ = harness
    path = '/api/mirror/sessions'
    session = post(path, {'audio': False})
    assert session['audio'] is False
    endpoint = f"http://127.0.0.1:{monitor.server_port}{path}/{session['id']}"
    with pytest.raises(HTTPError) as error:
        urlopen(endpoint + '/audio', timeout=2)
    assert error.value.code == 503
    with urlopen(endpoint + '/video', timeout=2) as video:
        assert video.read(5) == b'video'


def test_wake_is_available_before_first_frame_and_after_video_attaches(harness, post):
    monitor, _, events = harness
    path = '/api/mirror/sessions'
    session_id = post(path, {})['id']
    endpoint = f'{path}/{session_id}/input'
    for body in ({'action': 'home'}, {'action': 'wake', 'extra': True}):
        with pytest.raises(HTTPError) as error:
            post(endpoint, body)
        assert error.value.code == 409
    assert post(endpoint, {'action': 'wake'}) == {}
    monitor.mirror.attach(session_id)
    assert post(endpoint, {'action': 'wake'}) == {}
    assert events == ['wake', 'wake']


def test_reboot_ends_session_and_cannot_be_replayed(harness):
    monitor, stream, events = harness
    session_id = monitor.mirror.start()['id']
    monitor.mirror.attach(session_id)
    monitor.mirror.input(session_id, {'action': 'reboot'})
    assert stream.closed.is_set()
    with pytest.raises(mirror.MirrorError) as error:
        monitor.mirror.input(session_id, {'action': 'reboot'})
    assert error.value.status == 404
    assert events == ['reboot', 'stream closed', 'lease released']


def test_reboot_failure_releases_control_without_retry(harness, monkeypatch):
    monitor, stream, events = harness
    session_id = monitor.mirror.start()['id']
    monitor.mirror.attach(session_id)

    def disconnected():
        events.append('reboot attempted')
        raise DeviceError('adb disconnected')

    monkeypatch.setattr(stream, 'reboot', disconnected)
    with pytest.raises(mirror.MirrorError, match='未能确认') as error:
        monitor.mirror.input(session_id, {'action': 'reboot'})
    assert error.value.status == 503
    assert events == ['reboot attempted', 'stream closed', 'lease released']


def test_start_failure_and_unattached_expiry_release_control(harness, monkeypatch):
    monitor, stream, events = harness
    manager = monitor.mirror

    def failed(adb, control, max_size, *, max_fps, audio, video_bit_rate, keep_active):
        raise DeviceError('scrcpy unavailable')

    with monkeypatch.context() as mock:
        mock.setattr(mirror.ScrcpyStream, 'open', failed)
        with pytest.raises(DeviceError, match='scrcpy unavailable'):
            manager.start()
    session = manager.start()
    manager._expire_unattached(session['id'])
    with pytest.raises(mirror.MirrorError):
        manager.attach(session['id'])
    assert events == ['lease released', 'stream closed', 'lease released']


def test_frame_rate_options_validate_before_device_access_and_keep_resolution(harness, post, monkeypatch):
    _, stream, _ = harness
    path = '/api/mirror/sessions'
    with monkeypatch.context() as mock:
        mock.setattr(mirror, 'configured_adb', lambda _: pytest.fail('invalid frame rate accessed ADB'))
        for invalid in (False, True, 60.0, '60', None, [], -1, 61):
            with pytest.raises(HTTPError) as error:
                post(path, {'max_fps': invalid})
            assert error.value.code == 400
            assert json.load(error.value) == {'error': '不支持的镜像帧率'}
    for fps in (0, 15, 30, 45, 60, 90, 120):
        session = post(path, {'max_fps': fps, 'max_size': 720, 'expected_serial': 'mock-serial'})
        assert (stream.max_fps, stream.max_size) == (fps, 720)
        post(f"{path}/{session['id']}/close", {})


def test_stale_gesture_can_recover_on_the_same_video(harness, monkeypatch):
    monitor, stream, events = harness
    manager = monitor.mirror
    session_id = manager.start()['id']
    manager.attach(session_id)
    with monkeypatch.context() as mock:
        def stale(*args):
            raise ValueError('stale frame')
        mock.setattr(stream, 'touch', stale)
        with pytest.raises(mirror.MirrorError) as error:
            manager.input(session_id, touch('down'))
        assert error.value.status == 409
    manager.input(session_id, touch('cancel'))
    manager.input(session_id, dict(touch('down'), width=120, height=200))
    manager.input(session_id, dict(touch('up'), width=120, height=200))
    assert events == ['cancel', ('down', 100, 50, 120, 200), ('up', 100, 50, 120, 200)]
