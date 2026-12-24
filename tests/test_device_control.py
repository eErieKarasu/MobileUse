"""Device control arbitration with fake serials and no ADB traffic."""
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app_automation.config import load_game
from core.settings import Settings
from mobile import control
from mobile.adb import DeviceError
from mobile.device import MobileRuntime
from tasks import runner
from tasks.skills import PROJECT_ROOT


def test_control_is_per_serial_across_processes_and_released_on_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "_lock_directory", lambda: tmp_path)
    child = """
import os, sys
sys.path.insert(0, 'src')
from pathlib import Path
from mobile import control
control._lock_directory = lambda: Path(sys.argv[1])
lease = control.acquire_device_control("second-device")
try:
    control.acquire_device_control("first-device")
except control.DeviceControlBusy:
    os._exit(0)
sys.exit(1)
"""
    with control.acquire_device_control("first-device"):
        result = subprocess.run([sys.executable, "-c", child, str(tmp_path)], cwd=PROJECT_ROOT,
                                capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        # The child exited without closing its lease.
        with control.acquire_device_control("second-device"):
            pass
        with pytest.raises(control.DeviceControlBusy):
            control.acquire_device_control("first-device")
    with control.acquire_device_control("first-device"):
        pass


def test_task_and_manual_input_use_same_lease_even_on_interrupt(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "_lock_directory", lambda: tmp_path)
    serial = "fake-device"
    device = MobileRuntime(SimpleNamespace(serial=serial))
    closed = []
    observer = SimpleNamespace(close=lambda: closed.append(True))
    game = load_game(PROJECT_ROOT / "apps", "browndust2")

    def run():
        return runner.run_tasks(device, None, None, Settings(), game, "browndust2",
                                tmp_path / "logs", task_id="mail_reward", observer=observer)

    with control.acquire_device_control(serial), pytest.raises(control.DeviceControlBusy):
        run()
    assert closed == [True]
    assert not (tmp_path / "logs").exists()

    def interrupt(self, **kwargs):
        with pytest.raises(control.DeviceControlBusy):
            control.acquire_device_control(serial)
        raise KeyboardInterrupt

    monkeypatch.setattr("app_automation.runner.Agent.run", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run()
    assert closed == [True, True]
    with control.acquire_device_control(serial):
        pass


def test_unselected_device_cannot_take_control():
    with pytest.raises(DeviceError, match="No device selected"):
        control.acquire_device_control(None)
