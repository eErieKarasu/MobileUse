import subprocess
import time

import pytest

from mobile.adb import ADB, DeviceError
from mobile.device import MobileRuntime
from perception.screenshot import Screenshot, ScreenshotError
from cli.demo import make_screen


def test_adb_passes_argument_list_and_never_shell(monkeypatch):
    calls = []
    def invoke(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, b"device\n", b"")
    monkeypatch.setattr(subprocess, "run", invoke)
    adb = ADB(serial="USB-1")
    runtime = MobileRuntime(adb)
    runtime.size = (100, 200)
    runtime.tap(12, 34)
    assert calls[-1][0] == ["adb", "-s", "USB-1", "shell", "input", "tap", "12", "34"]
    assert all(kwargs["shell"] is False for _, kwargs in calls)


def test_remote_shell_injection_cannot_enter_package():
    runtime = MobileRuntime(ADB(serial="USB-1"))
    with pytest.raises(ValueError, match="package"):
        runtime.launch_app("com.game.app;reboot")


def test_no_adb_command_after_deadline(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: calls.append(args))
    adb = ADB(serial="x")
    adb.deadline = time.monotonic() - 1
    with pytest.raises(DeviceError, match="deadline"):
        adb.command("shell", "input", "tap", "1", "2")
    assert not calls


def test_deadline_between_connection_check_and_input(monkeypatch):
    calls = []
    adb = ADB(serial="x")
    def invoke(command, **kwargs):
        calls.append(command)
        adb.deadline = time.monotonic() - 1
        return subprocess.CompletedProcess(command, 0, b"device\n", b"")
    monkeypatch.setattr(subprocess, "run", invoke)
    device = MobileRuntime(adb)
    device.size = (100, 200)
    with pytest.raises(DeviceError, match="deadline"):
        device.tap(12, 34)
    assert calls == [["adb", "-s", "x", "get-state"]]


@pytest.mark.parametrize("output", [b"List of devices attached\n", b"x\tunauthorized\n",
                                   b"x\tdevice\ny\tdevice\n", b"x\toffline\n"])
def test_device_selection_fails_closed(monkeypatch, output):
    adb = ADB()
    monkeypatch.setattr(adb, "command", lambda *args, **kwargs: output)
    with pytest.raises(DeviceError):
        adb.connect()


def test_explicit_device_remains_pinned(monkeypatch):
    adb = ADB(serial="y")
    def enumerate_devices(*args, targeted):
        assert args == ("devices",) and targeted is False
        return b"x\tdevice\ny\tdevice\n"
    monkeypatch.setattr(adb, "command", enumerate_devices)
    assert adb.connect() == "y"


def test_corrupt_png_is_rejected():
    with pytest.raises(ScreenshotError):
        Screenshot.from_png(b"\x89PNG\r\n\x1a\ntruncated")


@pytest.mark.parametrize("output,ok", [
    (b"topResumedActivity=ActivityRecord{ab u0 com.test.game/.Main t2}", True),
    (b"mResumedActivity: ActivityRecord{ab u0 com.test.game/.Main t2}", True),
    (b"topResumedActivity=ActivityRecord{ab u0 com.test.game/.Main t2}\n"
     b"mResumedActivity: ActivityRecord{cd u0 com.android.settings/.Main t3}", False),
    (b"topResumedActivity=ActivityRecord{ab u0 com.android.settings/.Main t2}", False),
    (b"", False),
])
def test_foreground_check(monkeypatch, output, ok):
    adb = ADB(serial="x")
    monkeypatch.setattr(adb, "assert_connected", lambda: None)
    monkeypatch.setattr(adb, "command", lambda *args, **kwargs: output)
    runtime = MobileRuntime(adb)
    if ok:
        runtime.assert_foreground("com.test.game")
    else:
        with pytest.raises(DeviceError):
            runtime.assert_foreground("com.test.game")
