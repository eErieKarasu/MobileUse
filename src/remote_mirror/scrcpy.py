"""Local transport for the scrcpy 5.0.1 server and a single Android display.

Wire formats follow v5.0.1's doc/develop.md, device/Streamer.java and
app/src/control_msg.c. The scrcpy protocol is version-specific.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, suppress
from hashlib import file_digest
import os
from pathlib import Path
import secrets
import shutil
import socket
import struct
import subprocess
from threading import Lock
import time

from mobile.adb import ADB, DeviceError


VERSION = "5.0.1"
DEFAULT_MAX_SIZE = 1600
DEFAULT_MAX_FPS = 60
DEFAULT_VIDEO_BIT_RATE = 8_000_000
SERVER_SHA256 = "764eb6f79811d5211fe9df341120882ba9994c7a61b897d7bf3fb662e53bc536"
_MAX_PACKET = 16 * 1024 * 1024
_PCM_FRAME_BYTES = 4  # Two interleaved signed 16-bit samples at 48 kHz.
_MAX_AUDIO_PACKET = 1024 * _PCM_FRAME_BYTES  # v5.0.1 AudioConfig.MAX_READ_SIZE
_CLIPBOARD_MAX_BYTES = (1 << 18) - 14  # v5.0.1 message limit minus the clipboard header.
_SESSION = 1 << 63
_CONFIG = 1 << 62
_KEY = 1 << 61
_ACTIONS = {"down": 0, "up": 1, "move": 2, "cancel": 3}
_FINGER = (1 << 64) - 2  # SC_POINTER_ID_GENERIC_FINGER


def _server_file() -> Path:
    explicit = os.environ.get("MOBILEUSE_SCRCPY_SERVER")
    if explicit:
        candidates = [Path(explicit).expanduser()]
    else:
        executable = shutil.which("scrcpy")
        candidates = []
        if executable:
            binary = Path(executable).resolve()
            candidates.extend((binary.parent / "scrcpy-server", binary.parent.parent / "share/scrcpy/scrcpy-server"))
        candidates.extend(Path(prefix) / "share/scrcpy/scrcpy-server"
                          for prefix in ("/opt/homebrew", "/usr/local", "/usr"))
    for candidate in candidates:
        try:
            with candidate.open("rb") as server:
                if file_digest(server, "sha256").hexdigest() == SERVER_SHA256:
                    return candidate
        except OSError:
            continue
    raise DeviceError(f"需要官方 scrcpy-server-v{VERSION}；请将 MOBILEUSE_SCRCPY_SERVER 指向该发布文件")


def _read(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise DeviceError("scrcpy 媒体连接已关闭")
        data.extend(chunk)
    return bytes(data)


def _shutdown(sock: socket.socket) -> None:
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)  # Also wake a frames() reader on another thread.
    sock.close()


def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)


def _video_socket(port: int, process: subprocess.Popen, deadline: float) -> socket.socket:
    # adb forward accepts local connections before the Android server is listening.
    # Only a socket which delivered its dummy byte is the actual video connection.
    while (remaining := deadline - time.monotonic()) > 0:
        if process.poll() is not None:
            raise DeviceError("设备上的 scrcpy 服务启动失败，请检查 Android 版本和 USB 调试授权")
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=remaining)
        except OSError:
            pass
        else:
            try:
                if sock.recv(1) == b"\x00":
                    return sock
            except OSError:
                pass
            sock.close()
        time.sleep(0.05)
    raise DeviceError("等待设备端 scrcpy 视频通道超时")


def _session_size(header: bytes) -> tuple[int, int]:
    flags, width, height = struct.unpack(">III", header)
    if flags not in (0x80000000, 0x80000001) or not (0 < width <= 65535 and 0 < height <= 65535):
        raise DeviceError("scrcpy 视频尺寸无效")
    return width, height


def _touch_packet(action: str, x: int, y: int, width: int, height: int) -> bytes:
    pressure = 0 if action in ("up", "cancel") else 65535
    return struct.pack(">BBQIIHHHII", 2, _ACTIONS[action], _FINGER, x, y, width, height, pressure, 0, 0)


class ScrcpyStream:
    def __init__(self, video: socket.socket, controller: socket.socket | None,
                 size: tuple[int, int], resources: ExitStack, adb: ADB, audio_socket: socket.socket | None = None):
        self._video = video
        self._audio = audio_socket
        self._controller = controller
        self._size = size
        self._resources = resources
        self._adb = adb
        self._input_lock = Lock()
        self._closed = False
        self._contact: tuple[int, int] | None = None

    @classmethod
    def open(cls, adb: ADB, control: bool, max_size: int = DEFAULT_MAX_SIZE,
             *, max_fps: int = DEFAULT_MAX_FPS, audio: bool = True,
             video_bit_rate: int = DEFAULT_VIDEO_BIT_RATE, keep_active: bool = False) -> ScrcpyStream:
        server = _server_file()
        serial = adb.serial or adb.connect()
        identifier = f"{secrets.randbits(31):08x}"
        remote = f"/data/local/tmp/mobileuse-scrcpy-{identifier}.jar"
        address = f"localabstract:scrcpy_{identifier}"
        try:
            with ExitStack() as resources, ExitStack() as pending_audio:
                # cleanup=true also lets the server unlink itself if USB is removed.
                def remove(*args: str) -> None:
                    with suppress(DeviceError, OSError):
                        adb.command(*args)

                resources.callback(remove, "shell", "rm", "-f", remote)
                adb.command("push", str(server), remote)
                port_raw = adb.command("forward", "tcp:0", address).strip()
                if not port_raw.isdigit() or len(port_raw) > 5 or not 0 < int(port_raw) <= 65535:
                    raise DeviceError("ADB 未返回有效的本地转发端口")
                port = int(port_raw)
                tunnel = ExitStack()
                tunnel.callback(remove, "forward", "--remove", f"tcp:{port}")
                resources.callback(tunnel.close)
                args = [adb.executable, "-s", serial, "shell", f"CLASSPATH={remote}", "app_process", "/",
                        "com.genymobile.scrcpy.Server", VERSION, f"scid={identifier}", "tunnel_forward=true",
                        "video_codec=h264", f"max_size={max_size:d}", f"max_fps={max_fps:d}",
                        f"video_bit_rate={video_bit_rate:d}", f"keep_active={str(keep_active).lower()}",
                        f"audio={str(audio).lower()}", "audio_codec=raw", "audio_source=output", "send_device_meta=false",
                        "power_on=false", "clipboard_autosync=false", f"control={str(control).lower()}"]
                process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL)
                resources.callback(_stop_process, process)
                deadline = time.monotonic() + 12
                video = _video_socket(port, process, deadline)
                resources.callback(_shutdown, video)
                # DesktopConnection accepts video, audio, then control before sending codec metadata.
                audio_socket = None
                if audio:
                    audio_socket = socket.create_connection(("127.0.0.1", port), timeout=3)
                    pending_audio.callback(_shutdown, audio_socket)
                controller = None
                if control:
                    controller = socket.create_connection(("127.0.0.1", port), timeout=3)
                    resources.callback(_shutdown, controller)
                    controller.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    controller.settimeout(1)
                video.settimeout(max(0.01, deadline - time.monotonic()))
                if _read(video, 4) != b"h264":
                    raise DeviceError("设备未提供 H.264 镜像视频流")
                size = _session_size(_read(video, 12))
                # Existing connections survive removal. No new local client can attach.
                tunnel.close()
                video.settimeout(None)  # A stationary Android display may send no frames.
                if audio_socket is not None:
                    try:
                        audio_socket.settimeout(max(0.01, deadline - time.monotonic()))
                        # A disabled stream (including Android < 11) sends a zero codec id.
                        if _read(audio_socket, 4) != b"\x00raw":
                            raise DeviceError("设备未提供 PCM 音频")
                        audio_socket.settimeout(None)
                    except (OSError, DeviceError):
                        pending_audio.close()
                        audio_socket = None
                stream = cls(video, controller, size, resources.pop_all(), adb, audio_socket)
                pending_audio.pop_all()  # The stream now owns audio independently of video and control.
                return stream
        except OSError as exc:
            raise DeviceError("无法建立本地 scrcpy 连接，请检查 ADB 和设备状态") from exc

    @property
    def width(self) -> int:
        return self._size[0]

    @property
    def height(self) -> int:
        return self._size[1]

    @property
    def audio_available(self) -> bool:
        return self._audio is not None

    def audio_chunks(self) -> Iterator[bytes]:
        """Yield interleaved 48 kHz stereo PCM in signed little-endian 16-bit format."""
        audio = self._audio
        if audio is None:
            return
        try:
            while True:
                _, length = struct.unpack(">QI", _read(audio, 12))
                if length > _MAX_AUDIO_PACKET or length % _PCM_FRAME_BYTES:
                    raise DeviceError("scrcpy PCM 数据包长度无效")
                if length:
                    yield _read(audio, length)
        except (OSError, DeviceError) as exc:
            if self._audio is not None and not self._closed:
                raise DeviceError("scrcpy 音频流中断") from exc
        finally:
            self.close_audio()

    def close_audio(self) -> None:
        with self._input_lock:
            if self._audio is not None:
                audio, self._audio = self._audio, None
                _shutdown(audio)

    def frames(self) -> Iterator[bytes]:
        """Yield complete records: kind (u8), payload size (u32), PTS in µs (u64), Annex B data."""
        try:
            while True:
                header = _read(self._video, 12)
                flags, length = struct.unpack(">QI", header)
                if flags & _SESSION:
                    size = _session_size(header)
                    with self._input_lock:
                        # The device now maps input against the new session geometry.
                        self._size = size
                        self._cancel_contact()
                    continue
                if not 0 < length <= _MAX_PACKET:
                    raise DeviceError("scrcpy 视频数据包长度无效")
                kind = 0 if flags & _CONFIG else 1 if flags & _KEY else 2
                pts = flags & (_KEY - 1)
                yield struct.pack(">BIQ", kind, length, pts) + _read(self._video, length)
        except (OSError, DeviceError) as exc:
            if not self._closed:
                raise DeviceError("scrcpy 视频流中断") from exc

    def touch(self, action: str, x: int, y: int, width: int, height: int) -> None:
        with self._input_lock:
            controller = self._require_controller()
            if action not in _ACTIONS or not all(type(v) is int for v in (x, y, width, height)):
                raise ValueError("无效的触控动作或坐标")
            if self._size != (width, height) or not (0 <= x < width and 0 <= y < height):
                raise ValueError("触点与当前画面尺寸不匹配")
            if action == "cancel":
                self._cancel_contact()
                return
            if (self._contact is None) != (action == "down"):
                raise ValueError("触控动作与当前手势不匹配")
            controller.sendall(_touch_packet(action, x, y, width, height))
            self._contact = (x, y) if action in ("down", "move") else None

    def _require_controller(self) -> socket.socket:
        if self._controller is None or self._closed:
            raise DeviceError("镜像未启用设备控制")
        return self._controller

    def _cancel_contact(self) -> None:
        # The caller holds _input_lock. A rotation may put the last point outside
        # the new bounds, but Android must receive the current frame dimensions.
        if self._contact is not None and self._controller is not None:
            width, height = self._size
            x = min(self._contact[0], width - 1)
            y = min(self._contact[1], height - 1)
            self._contact = None
            self._controller.sendall(_touch_packet("cancel", x, y, width, height))

    def cancel_touch(self) -> None:
        with self._input_lock:
            self._cancel_contact()

    def _send_control(self, packet: bytes) -> None:
        with self._input_lock:
            controller = self._require_controller()
            self._cancel_contact()
            controller.sendall(packet)

    @staticmethod
    def _key_press(keycode: int, modifiers: int = 0) -> bytes:
        return b"".join(struct.pack(">BBIII", 0, action, keycode, 0, modifiers) for action in (0, 1))

    def _press_key(self, keycode: int) -> None:
        self._send_control(self._key_press(keycode))

    def back(self) -> None:
        self._press_key(4)  # KEYCODE_BACK

    def home(self) -> None:
        self._press_key(3)  # KEYCODE_HOME

    def recents(self) -> None:
        self._press_key(187)  # KEYCODE_APP_SWITCH

    def wake(self) -> None:
        self._press_key(224)  # KEYCODE_WAKEUP leaves an already awake device on.

    def rotate(self) -> None:
        self._send_control(bytes([11]))  # ROTATE_DEVICE toggles the Android display orientation.

    def text(self, value: str, *, select_all: bool = False) -> None:
        if not isinstance(value, str) or not value or "\x00" in value:
            raise ValueError("请输入有效文本")
        payload = value.encode("utf-8")
        if len(payload) > _CLIPBOARD_MAX_BYTES:
            raise ValueError("文本超出 scrcpy 剪贴板消息长度")
        # SET_CLIPBOARD: sequence 0 requests no acknowledgment. Android 7+
        # injects PASTE after setting the clipboard, including for Unicode text.
        paste = struct.pack(">BQBI", 9, 0, 1, len(payload)) + payload
        # KEYCODE_A with META_CTRL_ON targets the focused editor. Keep both commands
        # in one ordered write under the input lock. The search skill verifies the result.
        selection = self._key_press(29, 0x1000) if select_all else b""
        self._send_control(selection + paste)

    def reboot(self) -> None:
        with self._input_lock:
            self._require_controller()
            self._cancel_contact()
            self._adb.command("reboot")

    def close(self) -> None:
        with self._input_lock:
            if self._closed:
                return
            self._closed = True
            with suppress(OSError):
                self._cancel_contact()
        try:
            self.close_audio()
        finally:
            self._resources.close()
