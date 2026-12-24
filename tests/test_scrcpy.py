from __future__ import annotations

from contextlib import ExitStack
import hashlib
from pathlib import Path
import socket
import struct
import subprocess
import sys
from threading import Event, Thread

import pytest

from mobile.adb import DeviceError
from remote_mirror import scrcpy


def test_mirror_can_run_without_the_dashboard_or_automation_modules():
    script = """
from pathlib import Path
import sys
sys.path.insert(0, 'src')
for feature in ('dashboard', 'phone_agent', 'app_automation', 'tasks'):
    sys.modules[feature] = None
from remote_mirror.sessions import MirrorManager
manager = MirrorManager(Path('unused.yaml'))
assert manager.activities() == [] and not manager.controls_device()
manager.shutdown()
"""
    subprocess.run([sys.executable, '-c', script], cwd=Path(__file__).resolve().parents[1],
                   check=True, timeout=10)


class Socket:
    def __init__(self, data=b""):
        self.data = bytearray(data)
        self.sent = bytearray()
        self.closed = False

    def recv(self, length):
        # TCP may split every scrcpy header and payload.
        length = min(length, 3)
        result = self.data[:length]
        del self.data[:length]
        return bytes(result)

    def sendall(self, data):
        self.sent.extend(data)

    def settimeout(self, timeout):
        pass

    def setsockopt(self, *args):
        pass

    def shutdown(self, how):
        pass

    def close(self):
        self.closed = True


class Device:
    executable = "/configured/adb"
    serial = "selected-device"

    def __init__(self):
        self.calls = []

    def command(self, *args):
        self.calls.append(args)
        if args[:2] == ("forward", "tcp:0"):
            return b"32001\n"
        return b""


class Process:
    def __init__(self):
        self.stopped = False

    def poll(self):
        return None

    def terminate(self):
        self.stopped = True

    def wait(self, timeout):
        return 0


def session(width, height):
    return struct.pack(">III", 0x80000000, width, height)


def packet(flags, data):
    return struct.pack(">QI", flags, len(data)) + data


def start(monkeypatch, control, video_data, *, audio=True, audio_socket=None):
    video = Socket(b"\x00" + video_data)
    controller = Socket()
    process = Process()
    adb = Device()
    channels = [video]
    if audio:
        channels.append(audio_socket if audio_socket is not None else Socket(b"\x00raw"))
    if control:
        channels.append(controller)
    sockets = iter(channels)
    monkeypatch.setattr(scrcpy, "_server_file", lambda: "/mock/server.jar")
    monkeypatch.setattr(scrcpy.socket, "create_connection", lambda *a, **kw: next(sockets))
    commands = []

    def spawn(args, **kwargs):
        commands.append(args)
        return process

    monkeypatch.setattr(scrcpy.subprocess, "Popen", spawn)
    return adb, video, controller, process, commands


def test_pinned_server_overrides_installed_binary(tmp_path, monkeypatch):
    server = tmp_path / "release"
    server.write_bytes(b"release")
    monkeypatch.setenv("MOBILEUSE_SCRCPY_SERVER", str(server))
    with pytest.raises(DeviceError, match="5.0.1"):
        scrcpy._server_file()
    monkeypatch.setattr(scrcpy, "SERVER_SHA256", hashlib.sha256(b"release").hexdigest())
    assert scrcpy._server_file() == server


def test_open_negotiates_video_audio_then_control_and_frames_keep_pts(monkeypatch):
    data = (b"h264" + session(900, 1600) + packet(1 << 62, b"config") +
            packet((1 << 61) | 500, b"idr") + packet(501, b"p"))
    samples = struct.pack("<hhhh", -32768, 32767, 1234, -1234)
    audio = Socket(b"\x00raw" + packet(48000, samples))
    adb, video, control, process, commands = start(monkeypatch, True, data, audio_socket=audio)
    stream = scrcpy.ScrcpyStream.open(adb, True)
    assert commands[0][:4] == ["/configured/adb", "-s", "selected-device", "shell"]
    assert "control=true" in commands[0] and "power_on=false" in commands[0]
    assert "max_size=1600" in commands[0]
    assert {"video_bit_rate=8000000", "keep_active=false"} <= set(commands[0])
    assert "max_fps=60" in commands[0]
    assert {"audio=true", "audio_codec=raw", "audio_source=output"} <= set(commands[0])
    assert stream.audio_available
    audio_chunks = stream.audio_chunks()
    assert next(audio_chunks) == samples
    assert (stream.width, stream.height) == (900, 1600)
    assert len(adb.calls) == 3 and adb.calls[-1] == ("forward", "--remove", "tcp:32001")
    frames = stream.frames()
    for record in [(0, 0, b"config"), (1, 500, b"idr"), (2, 501, b"p")]:
        kind, pts, payload = record
        assert next(frames) == struct.pack(">BIQ", kind, len(payload), pts) + payload
    stream.touch("down", 42, 630, 900, 1600)
    stream.touch("move", 70, 690, 900, 1600)
    stream.touch("up", 70, 690, 900, 1600)
    assert len(control.sent) == 96
    assert struct.unpack(">BBQIIHHHII", control.sent[:32]) == (2, 0, (1 << 64) - 2, 42, 630, 900, 1600, 65535, 0, 0)
    assert control.sent[33] == 2 and control.sent[65] == 1 and control.sent[86:88] == b"\0\0"
    stream.back()
    assert bytes(control.sent[96:]) == bytes.fromhex("0000 00000004 00000000 00000000 0001 00000004 00000000 00000000")
    stream.close()
    stream.close()
    assert video.closed and audio.closed and control.closed and process.stopped
    assert not stream.audio_available
    assert adb.calls[-1] == ("shell", "rm", "-f", adb.calls[0][-1])


def test_new_session_cancels_contact_and_refuses_previous_dimensions(monkeypatch):
    adb, _, control, _, _ = start(monkeypatch, True, b"h264" + session(800, 600) + session(600, 800) + packet(1 << 62, b"new"))
    stream = scrcpy.ScrcpyStream.open(adb, True)
    try:
        stream.touch("down", 710, 120, 800, 600)
        assert next(stream.frames()).endswith(b"new")
        assert control.sent[33] == 3
        assert (stream.width, stream.height) == (600, 800)
        with pytest.raises(ValueError):
            stream.touch("up", 710, 120, 800, 600)
        stream.touch("down", 300, 120, 600, 800)
        with pytest.raises(ValueError):
            stream.touch("move", 600, 120, 600, 800)
    finally:
        stream.close()
    assert control.sent[-31] == 3


def test_idle_control_transport_receives_frames_without_sending_input(monkeypatch):
    data = b"h264" + session(360, 720) + session(720, 360) + packet(1 << 62, b"config")
    adb, _, controller, _, commands = start(monkeypatch, True, data)
    stream = scrcpy.ScrcpyStream.open(adb, True)
    try:
        assert {"control=true", "power_on=false", "clipboard_autosync=false"} <= set(commands[0])
        assert next(stream.frames()).endswith(b"config")
        stream.cancel_touch()
    finally:
        stream.close()
    assert not controller.sent


@pytest.mark.parametrize("max_size,max_fps", [(0, 0), (720, 120), (1080, 90), (1600, 30), (1920, 15)])
def test_view_only_server_forwards_output_audio_without_control(monkeypatch, max_size, max_fps):
    samples = struct.pack("<hh", -2048, 2048)
    audio = Socket(b"\x00raw" + packet(0, samples))
    adb, _, control, _, commands = start(monkeypatch, False, b"h264" + session(360, 720), audio_socket=audio)
    stream = scrcpy.ScrcpyStream.open(adb, False, max_size=max_size, max_fps=max_fps, audio=True)
    try:
        assert f"max_size={max_size}" in commands[0]
        assert f"max_fps={max_fps}" in commands[0]
        assert {"control=false", "audio=true", "audio_source=output", "audio_codec=raw"} <= set(commands[0])
        audio_chunks = stream.audio_chunks()
        assert next(audio_chunks) == samples
        for action in (stream.back, stream.home, stream.recents, stream.wake, stream.rotate,
                       lambda: stream.text("文字"), stream.reboot):
            with pytest.raises(DeviceError):
                action()
        with pytest.raises(DeviceError):
            stream.touch("down", 20, 40, 360, 720)
    finally:
        stream.close()
    assert audio.closed and not control.closed and not control.sent and ("reboot",) not in adb.calls


def test_cancel_and_back_release_last_touch_exactly_once(monkeypatch):
    adb, _, control, _, _ = start(monkeypatch, True, b"h264" + session(80, 100))
    stream = scrcpy.ScrcpyStream.open(adb, True)
    try:
        with pytest.raises(ValueError):
            stream.touch("move", 3, 7, 80, 100)
        stream.touch("down", 3, 7, 80, 100)
        stream.touch("move", 7, 11, 80, 100)
        stream.cancel_touch()
        stream.cancel_touch()
        assert len(control.sent) == 3 * 32
        assert struct.unpack_from(">BBQIIHHHII", control.sent, 64)[1:8] == (3, (1 << 64) - 2, 7, 11, 80, 100, 0)
        stream.touch("down", 13, 15, 80, 100)
        with pytest.raises(ValueError):
            stream.touch("down", 14, 16, 80, 100)
        stream.back()
        assert control.sent[129] == 3
        assert bytes(control.sent[160:]) == bytes.fromhex("0000 00000004 00000000 00000000 0001 00000004 00000000 00000000")
    finally:
        stream.close()
    assert len(control.sent) == 5 * 32 + 28


@pytest.mark.parametrize("method,expected", [
    ("home", bytes.fromhex("0000 00000003 00000000 00000000 0001 00000003 00000000 00000000")),
    ("recents", bytes.fromhex("0000 000000bb 00000000 00000000 0001 000000bb 00000000 00000000")),
    ("wake", bytes.fromhex("0000 000000e0 00000000 00000000 0001 000000e0 00000000 00000000")),
    ("rotate", b"\x0b"),
])
def test_toolbar_actions_cancel_the_gesture_before_sending(monkeypatch, method, expected):
    adb, _, control, _, _ = start(monkeypatch, True, b"h264" + session(80, 100))
    stream = scrcpy.ScrcpyStream.open(adb, True)
    try:
        stream.touch("down", 10, 20, 80, 100)
        getattr(stream, method)()
        assert control.sent[32:34] == b"\x02\x03"
        assert bytes(control.sent[64:]) == expected
    finally:
        stream.close()
    with pytest.raises(DeviceError):
        getattr(stream, method)()


@pytest.mark.parametrize("select_all", [False, True])
def test_paste_sends_ordered_key_and_clipboard_packets(monkeypatch, select_all):
    adb, _, control, _, commands = start(monkeypatch, True, b"h264" + session(80, 100))
    stream = scrcpy.ScrcpyStream.open(adb, True)
    value = " 中文\n🌙 "
    try:
        assert "clipboard_autosync=false" in commands[0]
        stream.touch("down", 10, 20, 80, 100)
        stream.text(value, select_all=select_all)
        assert control.sent[32:34] == b"\x02\x03"
        keys = bytes.fromhex("0000 0000001d 00000000 00001000 0001 0000001d 00000000 00001000") if select_all else b""
        assert bytes(control.sent[64:]) == keys + bytes.fromhex("09 0000000000000000 01 0000000d") + value.encode("utf-8")
        sent = bytes(control.sent)
        for invalid in ("", "a\x00b", "\ud800", "x" * (1 << 18)):
            with pytest.raises(ValueError):
                stream.text(invalid, select_all=select_all)
        assert bytes(control.sent) == sent
    finally:
        stream.close()


def test_reboot_uses_the_session_adb_serial_once_and_releases_finger_first(monkeypatch):
    _, _, control, _, _ = start(monkeypatch, True, b"h264" + session(80, 100))
    adb = scrcpy.ADB("/configured/adb", "selected-device")
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[-1] == "reboot":
            assert control.sent[32:34] == b"\x02\x03"
        stdout = b"32001\n" if "tcp:0" in command else b""
        return subprocess.CompletedProcess(command, 0, stdout, b"")

    monkeypatch.setattr(subprocess, "run", run)
    stream = scrcpy.ScrcpyStream.open(adb, True)
    try:
        stream.touch("down", 10, 20, 80, 100)
        stream.reboot()
    finally:
        stream.close()
    with pytest.raises(DeviceError):
        stream.reboot()
    assert [call for call in calls if "reboot" in call] == [["/configured/adb", "-s", "selected-device", "reboot"]]


@pytest.mark.parametrize("data", [b"h265", b"h264" + session(65536, 12), b"h264" + b"truncated"])
def test_bad_handshake_closes_every_acquired_resource(monkeypatch, data):
    audio = Socket(b"\x00raw")
    adb, video, control, process, _ = start(monkeypatch, True, data, audio_socket=audio)
    with pytest.raises(DeviceError):
        scrcpy.ScrcpyStream.open(adb, True)
    assert process.stopped and video.closed and audio.closed and control.closed
    assert adb.calls[-2] == ("forward", "--remove", "tcp:32001")
    assert adb.calls[-1] == ("shell", "rm", "-f", adb.calls[0][-1])


def test_wait_for_android_server_rejects_unready_forward_and_retries(monkeypatch):
    pending, ready = Socket(), Socket(b"\0")
    results = iter([pending, ready])
    monkeypatch.setattr(scrcpy.socket, "create_connection", lambda *a, **kw: next(results))
    monkeypatch.setattr(scrcpy.time, "sleep", lambda seconds: None)
    assert scrcpy._video_socket(32001, Process(), scrcpy.time.monotonic() + 3) is ready
    assert pending.closed


@pytest.mark.parametrize("length,payload", [(0, b""), (2**31, b""), (8, b"trunc")])
def test_invalid_or_truncated_frame_is_rejected(monkeypatch, length, payload):
    data = b"h264" + session(40, 40) + struct.pack(">QI", 10, length) + payload
    adb, _, _, _, _ = start(monkeypatch, False, data)
    stream = scrcpy.ScrcpyStream.open(adb, False)
    try:
        with pytest.raises(DeviceError):
            next(stream.frames())
    finally:
        stream.close()


def test_idle_video_reader_wakes_on_close():
    video, peer = socket.socketpair()
    closed = Event()
    with peer, ExitStack() as resources:
        resources.callback(scrcpy._shutdown, video)
        stream = scrcpy.ScrcpyStream(video, None, (1, 1), resources.pop_all(), Device())

        def read():
            list(stream.frames())
            closed.set()

        worker = Thread(target=read, daemon=True)
        worker.start()
        stream.close()
        assert closed.wait(2)
        worker.join()


@pytest.mark.parametrize("header", [b"\0\0\0\0", b"\0\0\0\1", b"opus", b"\0r"])
def test_unavailable_audio_leaves_video_and_control_connected(monkeypatch, header):
    audio = Socket(header)
    video_data = b"h264" + session(80, 100) + packet(12, b"frame")
    adb, _, control, _, _ = start(monkeypatch, True, video_data, audio_socket=audio)
    stream = scrcpy.ScrcpyStream.open(adb, True)
    try:
        assert audio.closed and not stream.audio_available
        assert list(stream.audio_chunks()) == []
        assert next(stream.frames()).endswith(b"frame")
        stream.back()
        assert control.sent
    finally:
        stream.close()


def test_client_without_audio_opens_video_then_control(monkeypatch):
    adb, _, control, _, commands = start(monkeypatch, True, b"h264" + session(80, 100), audio=False)
    stream = scrcpy.ScrcpyStream.open(adb, True, audio=False, video_bit_rate=24_000_000, keep_active=True)
    try:
        assert {"video_bit_rate=24000000", "keep_active=true", "power_on=false"} <= set(commands[0])
        assert "audio=false" in commands[0] and not stream.audio_available
        stream.back()
        assert control.sent
    finally:
        stream.close()


@pytest.mark.parametrize("length,payload", [(3, b"abc"), (4100, b""), (4, b"ab")])
def test_invalid_audio_frame_only_closes_audio(monkeypatch, length, payload):
    audio = Socket(b"\x00raw" + struct.pack(">QI", 0, length) + payload)
    adb, video, _, _, _ = start(monkeypatch, False, b"h264" + session(80, 100), audio_socket=audio)
    stream = scrcpy.ScrcpyStream.open(adb, False)
    try:
        with pytest.raises(DeviceError, match="音频流中断"):
            next(stream.audio_chunks())
        assert audio.closed and not stream.audio_available and not video.closed
    finally:
        stream.close()


@pytest.mark.parametrize("end_session", [False, True])
def test_idle_audio_reader_wakes_on_disconnect(end_session):
    audio, peer = socket.socketpair()
    first_chunk = Event()
    closed = Event()
    video = Socket()
    with peer, ExitStack() as resources:
        samples = struct.pack("<hh", -400, 400)
        peer.sendall(packet(0, samples))
        resources.callback(scrcpy._shutdown, video)
        stream = scrcpy.ScrcpyStream(video, None, (1, 1), resources.pop_all(), Device(), audio)
        try:
            def read():
                chunks = stream.audio_chunks()
                assert next(chunks) == samples
                first_chunk.set()
                list(chunks)
                closed.set()

            worker = Thread(target=read, daemon=True)
            worker.start()
            assert first_chunk.wait(2)
            if end_session:
                stream.close()
            else:
                stream.close_audio()
            assert closed.wait(2)
            worker.join()
            assert not stream.audio_available
            assert video.closed == end_session
        finally:
            stream.close()
