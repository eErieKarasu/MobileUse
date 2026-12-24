from __future__ import annotations

import math
import re
import shlex
import time
from collections.abc import Callable
from typing import Literal, Protocol

from mobile.adb import ADB, DeviceError
from mobile.apps import PACKAGE_RE, prepare_launcher_activity, resolve_launchable_app
from mobile.control import acquire_device_control
from mobile.desktop import DesktopQuery, DesktopState, read_desktop_state, read_foreground_window, visible_system_bars
from mobile.ime import (EditorBlock, EditorObservationState, EditorSnapshot, SearchEditorState, search_editor_active,
                        search_editor_observation, search_editor_snapshot, search_editor_state)
from perception.screenshot import Screenshot
from mobile.ui_tree import UiNode, UiTree, read_focused_app_editor, read_ime_search, read_ui_tree, search_entry_window_obstruction


class ForegroundMismatch(DeviceError):
    """The activity query succeeded but did not establish the sole target app."""

    def __init__(self, packages):
        self.packages = tuple(sorted(set(packages)))
        super().__init__("Configured game is not the sole foreground app; stopped")


class Runtime(Protocol):
    def set_deadline(self, deadline: float) -> None: ...
    def screenshot(self) -> Screenshot: ...
    def read_ui_tree(self) -> UiTree | None: ...
    def search_entry_obstruction(self, package: str, points: tuple[tuple[int, int], ...]) -> dict | None: ...
    def read_focused_app_editor(self, package: str, button_point: tuple[int, int] | None = None) -> UiTree | None: ...
    def tap_ui_target(self, x: int, y: int) -> None: ...
    def has_ime_search(self, package: str) -> bool: ...
    def search_editor_active(self, package: str) -> bool | None: ...
    def search_editor_state(self, package: str) -> SearchEditorState | None: ...
    def search_editor_observation(self, package: str) -> tuple[EditorObservationState | None, EditorBlock | None]: ...
    def read_ime_search_editor(self, package: str) -> UiTree | None: ...
    def prepare_ime_search(self, package: str, query: str) -> Callable[[], None] | None: ...
    def prepare_bound_ime_search(self, package: str, query: str, expected_editor: UiNode) -> Callable[[], None] | None: ...
    def tap(self, x: int, y: int) -> None: ...
    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> None: ...
    def back(self) -> None: ...
    def home(self) -> None: ...
    def recents(self) -> None: ...
    def desktop_state(self, check=None) -> DesktopState: ...
    def home_key_state(self, check=None, *, query: DesktopQuery) -> DesktopState: ...
    def resolve_launchable_app(self, label: str) -> str | None: ...
    def foreground_package(self) -> str | None: ...
    def foreground_window(self, package: str) -> bytes | None: ...
    def can_launch_app(self) -> bool: ...
    def prepare_launcher_activity(self, package_name: str) -> Callable[[], None]: ...
    def start_launcher_activity(self, package_name: str) -> None: ...
    def launch_app(self, package_name: str) -> None: ...
    def wait(self, seconds: float) -> None: ...
    def assert_foreground(self, package_name: str) -> None: ...


class MobileRuntime:
    def __init__(self, adb: ADB):
        self.adb = adb
        self.size: tuple[int, int] | None = None
        self._ui_tap_centers: set[tuple[int, int]] = set()
        self._launch_catalog: dict[str, str] | None = None

    def acquire_input_control(self):
        return acquire_device_control(self.adb.serial)

    def watch_ui_events(self):
        from contextlib import nullcontext
        watch = getattr(self.adb, "watch_ui_events", None)
        return watch() if callable(watch) else nullcontext()

    def set_deadline(self, deadline: float) -> None:
        self.adb.deadline = deadline
        self._launch_catalog = {}

    def display_rotation(self, rotation: int | Literal["portrait"]):
        """Temporarily pin a calibrated viewport and restore user preferences."""
        from mobile.display import fixed_display_rotation
        return fixed_display_rotation(self.adb, rotation)

    def reapply_display_rotation(self, rotation: int) -> None:
        from mobile.display import enforce_portrait_rotation
        enforce_portrait_rotation(self.adb, rotation)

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

    def read_ui_tree(self) -> UiTree | None:
        self._ui_tap_centers.clear()
        tree = read_ui_tree(self.adb)
        if tree:
            self._ui_tap_centers.update(n.center for n in tree.nodes if n.enabled and n.clickable)
        return tree

    def tap_ui_target(self, x: int, y: int) -> None:
        if type(x) is not int or type(y) is not int or (x, y) not in self._ui_tap_centers:
            raise DeviceError("Target unavailable in the last UI hierarchy")
        self._ui_tap_centers.clear()
        self.adb.assert_connected()
        self.adb.command("shell", "input", "tap", str(x), str(y))

    def has_ime_search(self, package: str) -> bool:
        return read_ime_search(self.adb, package, None) is not None

    def search_entry_obstruction(self, package, points):
        for area in visible_system_bars(self.adb):
            for x, y in points:
                if area[0] <= x < area[2] and area[1] <= y < area[3]:
                    return dict(source="window_insets", failure_reason="system_bar", point=[x, y],
                                bounds=list(area), coordinate_space="original_pixel_xyxy_exclusive")
        return search_entry_window_obstruction(self.adb, package, points)

    def read_focused_app_editor(self, package: str, button_point: tuple[int, int] | None = None) -> UiTree | None:
        return read_focused_app_editor(self.adb, package, button_point)

    def search_editor_active(self, package: str) -> bool | None:
        return search_editor_active(self.adb, package)

    def search_editor_state(self, package: str) -> SearchEditorState | None:
        return search_editor_state(self.adb, package)

    def search_editor_observation(self, package: str) -> tuple[EditorObservationState | None, EditorBlock | None]:
        return search_editor_observation(self.adb, package)

    def search_editor_snapshot(self, package: str) -> EditorSnapshot:
        return search_editor_snapshot(self.adb, package)

    def search_receiver_snapshot(self, package: str) -> EditorSnapshot:
        # Existing device adapters may supply their own per-editor observation.
        read = self.search_editor_snapshot
        if getattr(read, "__func__", None) is not MobileRuntime.search_editor_snapshot:
            return read(package)
        return search_editor_snapshot(self.adb, package, bind_transition=True)

    def read_ime_search_editor(self, package: str) -> UiTree | None:
        observed = read_ime_search(self.adb, package, None, allow_unidentified_key=True)
        if observed is None:
            return None
        tree, key = observed
        if key is None and self.search_editor_active(package) is not True:
            return None
        return tree

    def prepare_bound_ime_search(self, package: str, query: str, expected_editor: UiNode) -> Callable[[], None] | None:
        return self.prepare_ime_search(package, query, expected_editor=expected_editor)

    def prepare_ime_search(self, package: str, query: str, *, expected_editor: UiNode | None = None) -> Callable[[], None] | None:
        def binding():
            observed = read_ime_search(self.adb, package, query, allow_unidentified_key=expected_editor is not None)
            if not observed:
                return None
            tree, point = observed
            editor = next(node for node in tree.nodes if node.focused)
            if expected_editor and editor.identity != expected_editor.identity:
                return None
            if point:
                return ("tap", str(point[0]), str(point[1])), editor.identity, None
            # An anonymous keyboard is usable only with an explicit single-line
            # search action on the same live connection. Never guess from focus.
            state, _, connection = self.search_editor_snapshot(package)
            if expected_editor and state == "search" and connection:
                return ("keyevent", "KEYCODE_ENTER"), editor.identity, connection

        target = binding()
        if target is None:
            return None

        def send():
            if binding() != target:
                raise DeviceError("搜索键或接收输入的搜索框已改变。")
            self.assert_foreground(package)
            self.adb.command("shell", "input", *target[0])

        return send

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

    def recents(self) -> None:
        self.adb.assert_connected()
        self.adb.command("shell", "input", "keyevent", "KEYCODE_APP_SWITCH")

    def desktop_state(self, check=None) -> DesktopState:
        return read_desktop_state(self.adb, check)

    def home_key_state(self, check=None, *, query: DesktopQuery) -> DesktopState:
        return read_desktop_state(self.adb, check, query=query)

    def type_ascii(self, value: str) -> None:
        # Android's 'input text' uses %s for spaces and cannot type arbitrary
        # Unicode. Quote for the *device* shell even though host shell=False.
        if not re.fullmatch(r"[ -~]{1,1000}", value) or "%s" in value:
            raise ValueError("Text requires a Unicode input channel")
        self.adb.assert_connected()
        self.adb.command("shell", "input", "text", shlex.quote(value.replace(" ", "%s")))

    def resolve_launchable_app(self, label: str) -> str | None:
        return resolve_launchable_app(self.adb, label, catalog=self._launch_catalog)

    def can_launch_app(self) -> bool:
        """Check the phone agent's Activity Manager tool without sending an intent."""
        self.adb.assert_connected()
        return bool(self.adb.command("shell", "command -v am || :").strip())

    def prepare_launcher_activity(self, package_name: str) -> Callable[[], None]:
        return prepare_launcher_activity(self.adb, package_name)

    def start_launcher_activity(self, package_name: str) -> None:
        launch = self.prepare_launcher_activity(package_name)
        launch()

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

    def _resumed_packages(self) -> set[str]:
        self.adb.assert_connected()
        output = self.adb.command("shell", "dumpsys", "activity", "activities").decode(errors="replace")
        return set(re.findall(r"(?:topResumedActivity|mResumedActivity)[^\n]*?\s([\w.]+)/", output))

    def foreground_package(self) -> str | None:
        resumed = self._resumed_packages()
        return next(iter(resumed)) if len(resumed) == 1 else None

    def foreground_window(self, package: str) -> bytes | None:
        return read_foreground_window(self.adb, package)

    def assert_foreground(self, package_name: str) -> None:
        resumed = self._resumed_packages()
        if resumed != {package_name}:
            raise ForegroundMismatch(resumed)
