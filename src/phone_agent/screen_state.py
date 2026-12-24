"""Unified lazy perception snapshot for a single device observation window."""
from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Any

from mobile.ui_tree import UiTree
from perception.screenshot import Screenshot
from phone_agent.actions import read_device
from phone_agent.search_region import search_region
from phone_agent.search_visual import editor_snapshot, search_tree
from phone_agent.ui_actions import _current_tree


class ScreenState:
    """Lazy, budget-aware perception cache for foreground, UI tree, window, and screenshot."""

    def __init__(self, device: Any, remaining: Callable[[], float], *, package: str | None = None):
        self.device = device
        self.remaining = remaining
        self.package = package
        self._foreground: tuple[bool, str | None] = (False, None)
        self._windows: dict[str | None, bytes | None] = {}
        self._trees: dict[tuple[str | None, bool, bool], tuple[UiTree | None, bool]] = {}
        self._screen: Screenshot | None = None
        self._editor: dict[tuple[str | None, bool, bool], tuple[str, Any, bytes | None]] = {}

    def invalidate(self) -> None:
        self._foreground = (False, None)
        self._windows.clear()
        self._trees.clear()
        self._screen = None
        self._editor.clear()

    def foreground_package(self, *, refresh: bool = False) -> str | None:
        if refresh or not self._foreground[0]:
            pkg = read_device(self.device, "foreground_package", self.remaining)
            self._foreground = (True, pkg)
        return self._foreground[1]

    def foreground_window(self, package: str | None = None, *, refresh: bool = False) -> bytes | None:
        pkg = package if package is not None else self.package
        if refresh or pkg not in self._windows:
            reader = getattr(self.device, "foreground_window", None)
            self.remaining()
            win = reader(pkg) if callable(reader) else None
            self.remaining()
            self._windows[pkg] = win
        return self._windows[pkg]

    def screenshot(self, *, refresh: bool = False) -> Screenshot:
        if refresh or self._screen is None:
            self.remaining()
            self._screen = self.device.screenshot()
            self.remaining()
        return self._screen

    def ui_tree(
        self,
        expected_package: str | None = None,
        *,
        fallback: Callable[[], UiTree | None] | None = None,
        keep_mixed: bool = False,
        refresh: bool = False,
    ) -> tuple[UiTree | None, bool]:
        pkg = expected_package if expected_package is not None else self.package
        key = (pkg, fallback is not None, keep_mixed)
        if refresh or key not in self._trees:
            if fallback is not None or keep_mixed:
                result = search_tree(self.device, pkg, self.remaining, fallback=fallback, keep_mixed=keep_mixed)
            else:
                tree, _ = _current_tree(self.device, self.remaining, expected_package=pkg)
                result = (tree, False)
            self._trees[key] = result
        return self._trees[key]

    def editor_snapshot(
        self,
        package: str | None = None,
        *,
        locating_entry: bool = False,
        named_focus: bool = False,
        refresh: bool = False,
    ) -> tuple[str, Any, bytes | None]:
        pkg = package if package is not None else self.package
        key = (pkg, locating_entry, named_focus)
        if refresh or key not in self._editor:
            self.remaining()
            snap = editor_snapshot(self.device, pkg, locating_entry=locating_entry, named_focus=named_focus)
            self.remaining()
            self._editor[key] = snap
        return self._editor[key]

    def search_region(self, package: str | None = None, *, screen: Screenshot | None = None) -> dict | None:
        pkg = package if package is not None else self.package
        tree, _ = self.ui_tree(pkg)
        return search_region(tree, pkg, screen)

    def focused_app_reader(self, package: str | None = None, point: tuple[int, int] | None = None):
        pkg = package if package is not None else self.package
        reader = getattr(self.device, "read_focused_app_editor", None)
        return partial(reader, pkg, point) if callable(reader) else None
