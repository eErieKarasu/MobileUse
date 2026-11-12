from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass


class DeviceError(RuntimeError):
    pass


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

    def command(self, *args: str, targeted: bool = True) -> bytes:
        timeout = self.timeout
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - time.monotonic())
            if timeout <= 0:
                raise DeviceError("Task deadline reached before ADB command")
        command = [self.executable]
        if targeted:
            if not self.serial:
                raise DeviceError("No device selected")
            command += ["-s", self.serial]
        command.extend(args)
        try:
            result = subprocess.run(command, capture_output=True, timeout=timeout,
                                    check=False, shell=False)
        except FileNotFoundError as exc:
            raise DeviceError("adb not found; install Android SDK Platform-Tools") from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DeviceError("ADB command failed or timed out; no input retry") from exc
        if result.returncode:
            # Do not expose arbitrary subprocess output to the model.
            raise DeviceError(f"ADB command failed (exit {result.returncode}); check USB authorization")
        return result.stdout

    def devices(self) -> list[DeviceInfo]:
        output = self.command("devices", targeted=False).decode("utf-8", errors="replace")
        return [DeviceInfo(parts[0], parts[1]) for line in output.splitlines()
                if len(parts := line.split()) >= 2
                and parts[1] in {"device", "offline", "unauthorized", "recovery", "sideload"}]

    def connect(self) -> str:
        devices = self.devices()
        if self.serial:
            if not any(d.serial == self.serial and d.state == "device" for d in devices):
                raise DeviceError("Configured device is absent, offline, or unauthorized")
        else:
            if len(devices) != 1 or devices[0].state != "device":
                raise DeviceError("Connect exactly one authorized device, or configure device.serial")
            self.serial = devices[0].serial
        return self.serial

    def assert_connected(self) -> None:
        state = self.command("get-state").decode().strip()
        if state != "device":
            raise DeviceError("ADB device disconnected")
