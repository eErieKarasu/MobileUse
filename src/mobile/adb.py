from __future__ import annotations

import os
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Event, Thread


class DeviceError(RuntimeError):
    pass


class DeviceOffline(DeviceError):
    user_reason = "设备未连接，请重新连接。"


class DeviceUnauthorized(DeviceError):
    user_reason = "设备尚未授权调试，请在设备上确认调试授权。"


def _check_connection_state(state: str) -> None:
    if state == "offline":
        raise DeviceOffline("ADB device offline")
    if state == "unauthorized":
        raise DeviceUnauthorized("ADB device unauthorized")


@dataclass(frozen=True)
class DeviceInfo:
    serial: str
    state: str


class ADB:
    """Only this transport invokes subprocess. Arguments are never a shell string."""

    def __init__(self, executable: str = "adb", serial: str | None = None,
                 timeout: float = 15):
        self.executable = executable
        self.serial = serial
        self.timeout = timeout
        self.deadline: float | None = None

    def _command_timeout(self) -> float:
        timeout = self.timeout
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - time.monotonic())
            if timeout <= 0:
                raise DeviceError("Task deadline reached before ADB command")
        return timeout

    def command(self, *args: str, targeted: bool = True, input_data: bytes | None = None) -> bytes:
        result = self.command_result(*args, targeted=targeted, input_data=input_data)
        if result.returncode:
            if args == ("get-state",):
                error = result.stderr.strip().removeprefix(b"adb: ").removeprefix(b"error: ")
                if error.startswith(b"device unauthorized"):
                    raise DeviceUnauthorized("ADB device unauthorized")
                if error in {b"device offline", b"no devices/emulators found"} or (
                    error.startswith(b"device '") and error.endswith(b"' not found")
                ):
                    raise DeviceOffline("ADB device offline")
            # Do not expose arbitrary subprocess output to the model.
            raise DeviceError(f"ADB command failed (exit {result.returncode}); check USB authorization")
        return result.stdout

    def command_result(self, *args: str, targeted: bool = True,
                       input_data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        """Return both output streams for callers that interpret Android shell receipts."""
        timeout = self._command_timeout()
        command = [self.executable]
        if targeted:
            if not self.serial:
                raise DeviceError("No device selected")
            command += ["-s", self.serial]
        command.extend(args)
        try:
            return subprocess.run(command, input=input_data, capture_output=True, timeout=timeout,
                                  check=False, shell=False)
        except FileNotFoundError as exc:
            raise DeviceError("adb not found; install Android SDK Platform-Tools") from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DeviceError("ADB command failed or timed out; no input retry") from exc

    def app_listing(self) -> bytes:
        """Read localized Android application labels using scrcpy's list-only mode."""
        if not self.serial:
            raise DeviceError("No device selected")
        try:
            result = subprocess.run(
                ["scrcpy", "--list-apps", f"--serial={self.serial}"],
                env={**os.environ, "ADB": self.executable}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=self._command_timeout(), check=False,
            )
        except FileNotFoundError:
            return b""  # ADB-only installations can still resolve explicit package names.
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DeviceError("Could not query Android application labels") from exc
        return result.stdout if result.returncode == 0 else b""

    @contextmanager
    def watch_ui_events(self):
        """Retain only a wake-up signal from the selected device's activity/window log."""
        if not self.serial:
            raise DeviceError("No device selected")
        self._command_timeout()
        tags = ("wm_set_resumed_activity", "wm_on_resume_called", "wm_on_top_resumed_gained_called",
                "wm_task_moved", "am_set_resumed_activity", "am_on_resume_called", "input_focus")
        command = [self.executable, "-s", self.serial, "logcat", "-b", "events", "-v", "brief", "-T", "1",
                   *(tag + ":I" for tag in tags), "*:S"]
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, shell=False)
        except OSError:
            yield None
            return
        signal = Event()

        def read():
            for line in process.stdout:
                if line.startswith(b"I/"):
                    signal.set()

        reader = Thread(target=read, name="android-window-events", daemon=True)
        try:
            reader.start()
            yield signal
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=0.3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if reader.ident is not None:
                reader.join()
            process.stdout.close()

    def devices(self) -> list[DeviceInfo]:
        output = self.command("devices", targeted=False).decode("utf-8", errors="replace")
        return [DeviceInfo(parts[0], parts[1]) for line in output.splitlines()
                if len(parts := line.split()) >= 2
                and parts[1] in {"device", "offline", "unauthorized", "recovery", "sideload"}]

    def connect(self) -> str:
        devices = self.devices()
        if self.serial:
            state = next((d.state for d in devices if d.serial == self.serial), "offline")
            _check_connection_state(state)
            if state != "device":
                raise DeviceError("Configured device is unavailable")
        else:
            if len(devices) <= 1:
                _check_connection_state(devices[0].state if devices else "offline")
            if len(devices) != 1 or devices[0].state != "device":
                raise DeviceError("Connect exactly one authorized device, or configure device.serial")
            self.serial = devices[0].serial
        return self.serial

    def assert_connected(self) -> None:
        state = self.command("get-state").decode().strip()
        _check_connection_state(state)
        if state != "device":
            raise DeviceError("ADB device disconnected")
