"""Own a remote mirror session's scrcpy stream and manual input lease."""
from __future__ import annotations

from collections import deque
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from threading import Lock, Timer
from time import time
from uuid import uuid4

import yaml

from mobile.adb import DeviceError
from mobile.connection import configured_adb
from mobile.control import acquire_device_control, DeviceControlBusy
from remote_mirror.scrcpy import DEFAULT_MAX_FPS, DEFAULT_MAX_SIZE, DEFAULT_VIDEO_BIT_RATE, ScrcpyStream


MAX_TEXT_BYTES = 4096
MIRROR_MAX_SIZES = (0, 720, 1080, DEFAULT_MAX_SIZE, 1920, 2560)
MIRROR_FRAME_RATES = (0, 15, 30, 45, DEFAULT_MAX_FPS, 90, 120)
MIRROR_BIT_RATES = tuple(mbps * 1_000_000 for mbps in (2, 4, 8, 12, 16, 24, 32))


class MirrorError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class MirrorSession:
    id: str
    stream: ScrcpyStream
    fixed_control: bool
    resources: ExitStack
    input_lease: ExitStack
    managed_serial: str | None = None
    control_token: str | None = None
    attached: bool = False
    audio_attached: bool = False

    def accepts_token(self, token):
        return (self.control_token is not None and isinstance(token, str) and token.isascii()
                and compare_digest(self.control_token, token))


class MirrorManager:
    def __init__(self, config_path: Path, *, resolve_device=None, operation_busy=None):
        self.config_path = config_path
        self._resolve_device = resolve_device
        self._operation_busy = operation_busy
        self._lock = Lock()
        self._session: MirrorSession | None = None
        self._history = deque(maxlen=256)
        self._stopped = False

    def start(self, max_size: int = DEFAULT_MAX_SIZE, expected_serial: str | None = None,
              *, max_fps: int = DEFAULT_MAX_FPS, audio: bool = True, view_only: bool = False,
              managed_control: bool = False, video_bit_rate: int = DEFAULT_VIDEO_BIT_RATE,
              keep_active: bool = False, wake_on_connect: bool = False):
        if type(max_size) is not int or max_size not in MIRROR_MAX_SIZES:
            raise MirrorError(400, '不支持的镜像分辨率')
        if type(max_fps) is not int or max_fps not in MIRROR_FRAME_RATES:
            raise MirrorError(400, '不支持的镜像帧率')
        if type(video_bit_rate) is not int or video_bit_rate not in MIRROR_BIT_RATES:
            raise MirrorError(400, '不支持的镜像码率')
        if type(keep_active) is not bool or type(wake_on_connect) is not bool:
            raise MirrorError(400, '无效的镜像唤醒设置')
        if type(audio) is not bool:
            raise MirrorError(400, '无效的镜像音频设置')
        if type(view_only) is not bool:
            raise MirrorError(400, '无效的镜像只读设置')
        if view_only and (wake_on_connect or keep_active):
            raise MirrorError(400, '只读连接不支持唤醒设置')
        if type(managed_control) is not bool or (managed_control and view_only):
            raise MirrorError(400, '无效的镜像控制模式')
        with self._lock, ExitStack() as resources:
            if self._stopped:
                raise MirrorError(503, '面板正在关闭')
            if self._session is not None:
                raise MirrorError(409, '已有页面连接了镜像，请先断开该页面')
            try:
                adb = configured_adb(self.config_path)
            except (ValueError, OSError, yaml.YAMLError):
                raise MirrorError(400, '无法读取设备配置，请检查配置文件') from None
            try:
                serial = self._resolve_device(adb) if self._resolve_device else adb.connect()
            except DeviceError as exc:
                raise MirrorError(503, f'请检查 ADB、设备选择和 USB 调试授权。{exc}') from exc
            if expected_serial is not None and expected_serial != serial:
                raise MirrorError(409, '连接的设备已变更，请重新连接镜像')
            # Closing the session closes scrcpy before releasing this serial's input lock.
            input_lease = resources.enter_context(ExitStack())
            control = False
            if not view_only and (not managed_control or wake_on_connect) and not (
                    self._operation_busy and self._operation_busy()):
                with suppress(DeviceControlBusy):
                    lease = acquire_device_control(serial)
                    input_lease.callback(lease.close)
                    control = True

            has_controller = control or managed_control
            stream = ScrcpyStream.open(adb, has_controller, max_size, max_fps=max_fps, audio=audio,
                                       video_bit_rate=video_bit_rate, keep_active=keep_active and has_controller)
            resources.callback(stream.close)
            # Never let scrcpy send an asynchronous power key outside our input lease.
            wake_skipped = wake_on_connect and not control
            if wake_on_connect and control:
                try:
                    stream.wake()
                except (DeviceError, OSError) as exc:
                    raise MirrorError(503, '无法确认屏幕唤醒结果，请检查设备状态') from exc
                if managed_control:
                    input_lease.close()
                    control = False
            session_id = token_urlsafe(24)
            expiry = Timer(15, self._expire_unattached, args=(session_id,))
            expiry.daemon = True
            expiry.start()
            resources.callback(expiry.cancel)
            if control:
                input_lease.callback(self._finish_visit, serial, time())
            self._session = MirrorSession(session_id, stream, control, resources.pop_all(), input_lease,
                                          managed_serial=serial if managed_control else None)
            return {'id': session_id, 'serial': serial, 'control': control, 'audio': stream.audio_available,
                    'wake_skipped': wake_skipped}

    def _expire_unattached(self, session_id):
        with self._lock:
            session = self._session
            if session is None or session.id != session_id:
                return
            if not session.attached:
                self._close(session)
            elif not session.audio_attached and session.stream.audio_available:
                session.stream.close_audio()

    def _get(self, session_id):
        if self._session is None or self._session.id != session_id:
            raise MirrorError(404, '镜像连接已结束，请重新连接')
        return self._session

    def controls_device(self):
        with self._lock:
            return bool(self._session and (self._session.fixed_control or self._session.control_token))

    def _finish_visit(self, serial, started_at):
        # The manual input lease can end while its video stream stays open for a preview.
        self._history.append(dict(id=str(uuid4()), kind='mirror', title='远程镜像', serial=serial,
                                  detail='手动控制', status='finished', started_at=started_at,
                                  updated_at=time(), href=None))

    def activities(self):
        with self._lock:
            return list(self._history)

    def close_view(self):
        with self._lock:
            if self._session and not (self._session.fixed_control or self._session.control_token):
                self._close(self._session)

    def attach(self, session_id):
        with self._lock:
            session = self._get(session_id)
            if session.attached:
                raise MirrorError(409, '镜像视频已在播放')
            session.attached = True
            return session.stream

    def attach_audio(self, session_id):
        with self._lock:
            session = self._get(session_id)
            if not session.stream.audio_available:
                raise MirrorError(503, '设备音频不可用')
            if session.audio_attached:
                raise MirrorError(409, '镜像音频已在播放')
            session.audio_attached = True
            return session.stream

    def acquire_control(self, session_id):
        with self._lock:
            session = self._get(session_id)
            if session.managed_serial is None:
                raise MirrorError(403, '此镜像不支持切换控制权')
            if session.control_token is not None or (self._operation_busy and self._operation_busy()):
                return None
            token = token_urlsafe(24)
            try:
                lease = acquire_device_control(session.managed_serial)
            except DeviceControlBusy:
                return None
            session.input_lease.callback(lease.close)
            session.input_lease.callback(self._finish_visit, session.managed_serial, time())
            session.control_token = token
            return token

    def release_control(self, session_id, token):
        with self._lock:
            session = self._session
            if not session or session.id != session_id or not session.accepts_token(token):
                return
            try:
                # Scrcpy sends a cancel only if this controller has an active touch.
                session.stream.cancel_touch()
            except (DeviceError, OSError) as exc:
                self._close(session)
                raise MirrorError(503, '设备控制连接已中断，请重新连接') from exc
            session.control_token = None
            session.input_lease.close()

    def _chat_session(self, serial):
        session = self._session
        if (serial and session is not None and session.managed_serial == serial
                and session.control_token is None and session.attached):
            return session
        return None

    def prepare_chat_replacement(self, serial):
        with self._lock:
            session = self._chat_session(serial)
        if session is None:
            return None

        def replace(value):
            if not self._send_chat_text(serial, value, replace_in=session):
                raise DeviceError('全选粘贴前镜像连接或控制状态已变化')

        return replace

    def type_chat_text(self, serial: str, value: str) -> bool:
        """Paste for a runner that already owns this serial's device input lock."""
        return self._send_chat_text(serial, value)

    def _send_chat_text(self, serial, value, *, replace_in=None):
        with self._lock:
            session = self._chat_session(serial)
            if session is None or (replace_in is not None and session is not replace_in):
                return False
            try:
                self._input(session, {'action': 'text', 'text': value}, select_all=replace_in is not None)
            except (DeviceError, OSError) as exc:
                self._close(session)
                raise DeviceError('文字输入结果未确认，请检查镜像连接') from exc
            return True

    def input(self, session_id, body):
        with self._lock:
            session = self._get(session_id)
            if session.managed_serial is not None:
                if not session.accepts_token(body.get('control_token')):
                    raise MirrorError(403, '当前镜像仅可观看')
                body = body.copy()
                del body['control_token']
            elif not session.fixed_control:
                raise MirrorError(403, '当前镜像仅可观看')
            # A sleeping screen may not deliver a first frame. The controller is ready at creation.
            if not session.attached and body != {'action': 'wake'}:
                raise MirrorError(409, '请等待镜像视频连接')
            try:
                if body != {'action': 'reboot'}:
                    return self._input(session, body)
                session.stream.reboot()
            except (DeviceError, OSError) as exc:
                self._close(session)
                message = ('未能确认设备收到了重启命令，请检查设备状态'
                           if body == {'action': 'reboot'} else '设备控制连接已中断，请重新连接')
                raise MirrorError(503, message) from exc
            except ValueError as exc:
                raise MirrorError(409, '手势或画面尺寸已改变，请重新按下') from exc
            # Reboot ends this session even if the device takes a while to go offline.
            self._close(session)

    @staticmethod
    def _input(session, body, *, select_all=False):
        action = body.get('action')
        if set(body) == {'action'} and action in ('back', 'home', 'recents', 'wake', 'rotate'):
            getattr(session.stream, action)()
            return
        if action == 'text':
            value = body.get('text')
            if set(body) != {'action', 'text'} or not isinstance(value, str) or not value or '\x00' in value:
                raise MirrorError(400, '请输入有效文本')
            try:
                length = len(value.encode('utf-8'))
            except UnicodeEncodeError:
                raise MirrorError(400, '文本中含有无效的 Unicode 字符') from None
            if length > MAX_TEXT_BYTES:
                raise MirrorError(413, f'每次最多发送 {MAX_TEXT_BYTES} 字节的 UTF-8 文本')
            if select_all:
                session.stream.text(value, select_all=True)
            else:
                session.stream.text(value)
            return
        if set(body) != {'action', 'x', 'y', 'width', 'height'}:
            raise MirrorError(400, '触控请求缺少有效的动作或画面坐标')
        if action not in ('down', 'move', 'up', 'cancel'):
            raise MirrorError(400, '不支持此触控动作')
        x, y, width, height = (body[key] for key in ('x', 'y', 'width', 'height'))
        if (not all(type(value) is int for value in (x, y, width, height))
                or not (0 <= x < width <= 65535 and 0 <= y < height <= 65535)):
            raise MirrorError(400, '触控坐标超出画面范围')
        if action == 'cancel':
            session.stream.cancel_touch()
        else:
            session.stream.touch(action, x, y, width, height)

    def _close(self, session):
        self._session = None
        session.resources.close()  # Close scrcpy and its active touch before yielding the input lease.

    def close(self, session_id):
        with self._lock:
            if self._session and self._session.id == session_id:
                self._close(self._session)

    def shutdown(self):
        with self._lock:
            self._stopped = True
            if self._session is not None:
                self._close(self._session)
