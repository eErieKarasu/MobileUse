"""Read the selected Android device's connection status and configured name."""
from __future__ import annotations

from pathlib import Path
from threading import Lock
from time import monotonic

import yaml

from mobile.adb import ADB, DeviceError
from mobile.connection import configured_adb


def _device_name(adb: ADB) -> str | None:
    try:
        output = adb.command("shell", "settings", "get", "global", "device_name")
        name = output.decode("utf-8").rstrip("\r\n")
    except (DeviceError, OSError, ValueError):
        return None
    value = name.strip().casefold()
    if not value or value == "null" or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in name):
        return None
    # Some Android versions print settings-provider failures even with exit code 0.
    if value.startswith(("error:", "error while accessing", "exception occurred", "java.lang.",
                         "security exception:", "permission denial:", "permission denied", "cmd:",
                         "can't find service", "settings:", "/system/bin/sh:", "sh:", "usage:")):
        return None
    return name


def _status(adb: ADB, serial: str | None) -> dict[str, str]:
    devices = adb.devices()
    if not serial and len(devices) > 1:
        return {"status": "multiple"}
    states = set()
    for device in devices:
        if serial and device.serial != serial:
            continue
        if device.state == "device":
            result = {"status": "connected"}
            adb.serial = device.serial
            name = _device_name(adb)
            if name:
                result["name"] = name
            return result
        states.add(device.state)
    if "unauthorized" in states:
        return {"status": "unauthorized"}
    if not states or states == {"offline"}:
        return {"status": "disconnected"}
    return {"status": "unknown"}


class DeviceStatusProbe:
    def __init__(self, config_path: Path, *, adb_factory=None, clock=None):
        self._config_path = Path(config_path).resolve()
        self._adb_factory = ADB if adb_factory is None else adb_factory
        self._clock = monotonic if clock is None else clock
        self._lock = Lock()
        self._next_check: float | None = None
        self._status = {"status": "unknown"}

    def get(self) -> dict[str, str]:
        with self._lock:
            if self._next_check is not None and self._clock() < self._next_check:
                return self._status
            try:
                adb = configured_adb(self._config_path, timeout_limit=3, adb_factory=self._adb_factory)
                self._status = _status(adb, adb.serial)
            except (DeviceError, OSError, ValueError, yaml.YAMLError):
                self._status = {"status": "unknown"}
            self._next_check = self._clock() + 3
            return self._status
