from __future__ import annotations

import math
import re
import time
from typing import Protocol

from mobile.adb import ADB, DeviceError
from mobile.screenshot import Screenshot


PACKAGE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")


class Runtime(Protocol):
    def set_deadline(self, deadline: float) -> None: ...
    def screenshot(self) -> Screenshot: ...
    def tap(self, x: int, y: int) -> None: ...
    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> None: ...
    def back(self) -> None: ...
    def home(self) -> None: ...
    def launch_app(self, package_name: str) -> None: ...
    def wait(self, seconds: float) -> None: ...
    def assert_foreground(self, package_name: str) -> None: ...


class MobileRuntime:
    def __init__(self, adb: ADB):
        self.adb = adb
        self.size: tuple[int, int] | None = None

    def set_deadline(self, deadline: float) -> None:
        self.adb.deadline = deadline

    def screenshot(self) -> Screenshot:
        self.adb.assert_connected()
        screen = Screenshot.from_png(self.adb.command("exec-out", "screencap", "-p"))
        self.size = (screen.width, screen.height)
        return screen

    def _point(self, x: int, y: int) -> None:
        if type(x) is not int or type(y) is not int:
            raise ValueError("Coordinates must be integers")
        if self.size is None or not (0 <= x < self.size[0] and 0 <= y < self.size[1]):
            raise ValueError("Coordinates outside the last screenshot")

    def tap(self, x: int, y: int) -> None:
        self._point(x, y)
        self.adb.assert_connected()
        self.adb.command("shell", "input", "tap", str(x), str(y))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> None:
        self._point(x1, y1)
        self._point(x2, y2)
        if type(duration) is not int or not 100 <= duration <= 2000:
            raise ValueError("Swipe duration must be 100..2000 ms")
        self.adb.assert_connected()
        self.adb.command("shell", "input", "swipe", *map(str, (x1, y1, x2, y2, duration)))

    def back(self) -> None:
        self.adb.assert_connected()
        self.adb.command("shell", "input", "keyevent", "KEYCODE_BACK")

    def home(self) -> None:
        self.adb.assert_connected()
        self.adb.command("shell", "input", "keyevent", "KEYCODE_HOME")

    def launch_app(self, package_name: str) -> None:
        if not PACKAGE_RE.fullmatch(package_name):
            raise ValueError("Invalid Android package name")
        self.adb.assert_connected()
        # Only a validated package may reach Android's shell; no model strings.
        result = self.adb.command("shell", "monkey", "-p", package_name,
                                  "-c", "android.intent.category.LAUNCHER", "1")
        if b"Events injected: 1" not in result:
            raise DeviceError("Could not launch configured game")

    def wait(self, seconds: float) -> None:
        if isinstance(seconds, bool) or not math.isfinite(seconds) or not 0 <= seconds <= 30:
            raise ValueError("Wait must be 0..30 seconds")
        time.sleep(seconds)

    def assert_foreground(self, package_name: str) -> None:
        self.adb.assert_connected()
        output = self.adb.command("shell", "dumpsys", "activity", "activities").decode(errors="replace")
        top = re.findall(r"topResumedActivity[^\n]*?\s([\w.]+)/", output)
        resumed = top or re.findall(r"mResumedActivity[^\n]*?\s([\w.]+)/", output)
        if not resumed or set(resumed) != {package_name}:
            raise DeviceError("Configured game is not the sole foreground app; stopped")
