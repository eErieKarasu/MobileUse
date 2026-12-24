"""Read the active accessibility window locally, without storing a dump on the device."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
from xml.etree import ElementTree

from mobile.adb import ADB, DeviceError, DeviceOffline, DeviceUnauthorized


@dataclass(frozen=True, repr=False)
class UiNode:
    path: tuple[int, ...]
    package: str
    resource_id: str
    class_name: str
    text: str
    description: str
    hint: str
    bounds: tuple[int, int, int, int]
    enabled: bool
    clickable: bool
    focused: bool
    password: bool | None
    checkable: bool
    checked: bool | None
    selected: bool | None
    showing_hint: bool | None = None
    editable: bool | None = None
    text_present: bool = field(default=True, compare=False)
    hint_present: bool = field(default=True, compare=False)
    scrollable: bool = False

    @property
    def identity(self):
        return self.package, self.class_name, self.resource_id, self.path, self.bounds

    @property
    def center(self) -> tuple[int, int]:
        left, top, right, bottom = self.bounds
        return (left + right) // 2, (top + bottom) // 2

    def contains(self, x, y):
        left, top, right, bottom = self.bounds
        return left <= x < right and top <= y < bottom


@dataclass(frozen=True)
class UiTree:
    nodes: tuple[UiNode, ...] = field(repr=False)
    display_rotation: int | None = None
    window_bounds: tuple[int, int, int, int] | None = None
    system_bar_bounds: tuple[tuple[int, int, int, int], ...] = ()

    @property
    def sole_package(self) -> str | None:
        packages = {node.package for node in self.nodes}
        if len(packages) != 1:
            return None
        return packages.pop() or None


_BOUNDS = re.compile(r"\[(\d{1,5}),(\d{1,5})\]\[(\d{1,5}),(\d{1,5})\]")
_BOOL = {"true": True, "false": False}


def _bounds(element):
    match = _BOUNDS.fullmatch(element.get("bounds", ""))
    if match:
        left, top, right, bottom = map(int, match.groups())
        if left < right and top < bottom:
            return left, top, right, bottom


def _rotation(element):
    value = element.get("rotation")
    return int(value) if value in {"0", "1", "2", "3"} else None


def _dump_root(data: bytes, tag: str):
    if len(data) > 2_000_000 or b"\x00" in data or b"<!DOCTYPE" in data.upper():
        return None
    # The command prints a success receipt after closing the XML output.
    closing = f"</{tag}>".encode()
    end = data.find(closing)
    if end < 0:
        return None
    try:
        root = ElementTree.fromstring(data[:end + len(closing)].strip())
    except (ElementTree.ParseError, LookupError, ValueError):
        return None
    return root if root.tag == tag else None


def _hierarchy(root) -> UiTree | None:
    nodes = []
    pending = [(el, (i,)) for i, el in enumerate(root)]
    while pending:
        el, path = pending.pop()
        if len(path) > 64 or len(nodes) + len(pending) > 12_000:
            return None
        attrs = el.attrib
        if el.tag != "node" or attrs.get("visible-to-user") == "false":
            continue
        pending.extend((child, (*path, i)) for i, child in enumerate(el))
        bounds = _bounds(el)
        if bounds is None:
            continue
        password = _BOOL.get(attrs.get("password"))
        class_name = attrs.get("class", "")
        private = password is True or (class_name == "android.widget.EditText" and password is not False)
        nodes.append(UiNode(
            path, attrs.get("package", ""), attrs.get("resource-id", ""), class_name,
            "" if private else attrs.get("text", ""), "" if private else attrs.get("content-desc", ""),
            "" if private else attrs.get("hint", ""), bounds,
            attrs.get("enabled") == "true", attrs.get("clickable") == "true", attrs.get("focused") == "true",
            password, attrs.get("checkable") == "true", _BOOL.get(attrs.get("checked")),
            _BOOL.get(attrs.get("selected")), _BOOL.get(attrs.get("showing-hint-text")), _BOOL.get(attrs.get("editable")),
            text_present="text" in attrs, hint_present="hint" in attrs, scrollable=attrs.get("scrollable") == "true"))
    return UiTree(tuple(nodes), display_rotation=_rotation(root)) if nodes else None


def parse_ui_tree(data: bytes) -> UiTree | None:
    root = _dump_root(data, "hierarchy")
    return _hierarchy(root) if root is not None else None


def _read_dump(adb: ADB, *, all_windows=False) -> bytes:
    adb.assert_connected()
    try:
        # A pipe supplies an fd the Android FileWriter can open. The static shell
        # pipeline streams the active window to the host and creates no XML file.
        options = " --windows" if all_windows else ""
        return adb.command("exec-out", f"uiautomator dump{options} /proc/self/fd/1 | cat")
    except (DeviceOffline, DeviceUnauthorized):
        raise
    except DeviceError:
        adb.assert_connected()
        return b""


def read_ui_tree(adb: ADB) -> UiTree | None:
    return parse_ui_tree(_read_dump(adb))


_ACTION_KEY_IDS = {"key_pos_ime_action", "key_enter", "enter_key", "key_action", "action_key", "ime_action"}


def _search_key(node: UiNode) -> bool:
    labels = {text.strip().casefold() for text in (node.text, node.description) if text.strip()}
    if not node.enabled or not labels or not labels <= {"search", "search key", "搜索", "搜索键", "搜尋", "搜尋鍵"}:
        return False
    # A toolbar Search button or a completion suggestion can carry the same label.
    # LatinIME exposes virtual Key nodes; other keyboards expose the enter key id.
    key_id = node.resource_id.rsplit("/", 1)[-1].casefold()
    return node.class_name.endswith(".Key") or key_id in _ACTION_KEY_IDS


def _different_action_key(node):
    if not node.enabled:
        return False
    labels = {text.strip().casefold() for text in (node.text, node.description) if text.strip()}
    if node.resource_id.rsplit("/", 1)[-1].casefold() in _ACTION_KEY_IDS:
        return bool(labels) and not _search_key(node)
    return (node.clickable or node.class_name.endswith(".Key")) and bool(labels & {
        "enter", "return", "send", "next", "done", "go", "回车", "换行", "发送", "下一项", "完成", "前往",
    })


def _window_exposes(windows, target, area):
    # On display 0, even an overlapping window from the same app obscures the target.
    x1, y1, x2, y2 = area
    try:
        target_layer = int(target.attrib["layer"])
        for window in windows:
            if int(window.attrib["layer"]) < target_layer:
                continue
            bounds = _BOUNDS.fullmatch(window.get("bounds", ""))
            if not bounds:
                return False
            left, top, right, bottom = map(int, bounds.groups())
            if window is target:
                if not (left <= x1 < x2 <= right and top <= y1 < y2 <= bottom):
                    return False
            elif max(left, x1) < min(right, x2) and max(top, y1) < min(bottom, y2):
                return False
    except (KeyError, ValueError):
        return False
    return True


def _window_at_point(windows, target, point):
    x, y = point
    return _window_exposes(windows, target, (x, y, x + 1, y + 1))


def _system_bar_window(window):
    if window.get("type") in {"TYPE_STATUS_BAR", "TYPE_NAVIGATION_BAR"}:
        return True
    if window.get("type") == "TYPE_SYSTEM" and window.get("title") in {"StatusBar", "NavigationBar", "NavigationBar0"}:
        roots = window.findall("hierarchy/node")
        return bool(roots) and all(n.get("package") == "com.android.systemui" for n in roots)
    return False


def search_entry_window_obstruction(adb, package, points):
    """Read the window over a proposed tap; a feed page need not expose an editor."""
    root = _dump_root(_read_dump(adb, all_windows=True), "displays")
    displays = root.findall("./display[@id='0']") if root is not None else []
    if len(displays) != 1:
        return None
    windows = list(displays[0].iter("window"))
    focused = [w for w in windows if w.get("focused") == "true"]
    if len(focused) != 1:
        return None
    owner = focused[0]
    owner_nodes = owner.findall("hierarchy/node")
    if owner.get("type") != "TYPE_APPLICATION" or any(node.get("package") != package for node in owner_nodes):
        return dict(source="accessibility_windows", failure_reason="different_focused_window", point=list(points[0]))
    if not owner_nodes:
        return None
    try:
        layer = int(owner.attrib["layer"])
        covers = [w for w in windows if w is not owner and int(w.attrib["layer"]) >= layer]
    except (KeyError, ValueError):
        return None
    app_bounds = _bounds(owner)
    for x, y in points:
        if app_bounds and not (app_bounds[0] <= x < app_bounds[2] and app_bounds[1] <= y < app_bounds[3]):
            return dict(source="accessibility_windows", failure_reason="outside_app_window", point=[x, y],
                        bounds=list(app_bounds), coordinate_space="original_pixel_xyxy_exclusive")
        for other in covers:
            area = _bounds(other)
            if area and area[0] <= x < area[2] and area[1] <= y < area[3]:
                reason = "system_bar" if _system_bar_window(other) else "covered_by_window"
                return dict(source="accessibility_windows", failure_reason=reason, point=[x, y],
                            bounds=list(area), coordinate_space="original_pixel_xyxy_exclusive")
    return None


def _focused_app_editor(adb, package):
    root = _dump_root(_read_dump(adb, all_windows=True), "displays")
    if root is None:
        return None  # Older dump tools can silently return a single hierarchy.
    displays = root.findall("./display[@id='0']")
    if len(displays) != 1:
        return None
    windows = list(displays[0].iter("window"))
    focused = [w for w in windows if w.get("focused") == "true"]
    if len(focused) != 1 or focused[0].get("type") != "TYPE_APPLICATION":
        return None
    app_root = focused[0].find("hierarchy")
    if app_root is None:
        return None
    app = _hierarchy(app_root)
    if not app or app.sole_package != package:
        return None
    fields = [n for n in app.nodes if n.focused]
    if len(fields) != 1:
        return None
    field = fields[0]
    if field.class_name != "android.widget.EditText" or not field.enabled or field.password is not False or field.editable is False:
        return None
    owner = focused[0]
    try:
        layer = int(owner.attrib["layer"])
        bars = tuple(area for w in windows if _system_bar_window(w) and int(w.attrib["layer"]) >= layer
                     and (area := _bounds(w)) is not None)
    except (KeyError, ValueError):
        return None
    rotation = _rotation(displays[0])
    if app.display_rotation is not None:
        if rotation is not None and rotation != app.display_rotation:
            return None
        rotation = app.display_rotation
    app = replace(app, display_rotation=rotation, window_bounds=_bounds(owner), system_bar_bounds=bars)
    return windows, owner, app, field


def read_focused_app_editor(adb: ADB, package: str, button_point=None) -> UiTree | None:
    """Observe the exposed application editor independently of any keyboard action."""
    current = _focused_app_editor(adb, package)
    if current is None:
        return None
    windows, owner, app, field = current
    if not _window_exposes(windows, owner, field.bounds):
        return None
    if button_point is not None and not _window_at_point(windows, owner, button_point):
        return None
    return app


def read_ime_search(adb: ADB, package: str, query: str | None, *,
                    allow_unidentified_key=False) -> tuple[UiTree, tuple[int, int] | None] | None:
    """Bind a soft keyboard's search key and its focused editor in one system snapshot."""
    current = _focused_app_editor(adb, package)
    if current is None:
        return None
    windows, owner, app, field = current
    if query is not None and (field.showing_hint is True or field.text != query):
        return None
    keyboards = [w for w in windows if w.get("type") == "TYPE_INPUT_METHOD"]
    if len(keyboards) != 1:
        return None
    keyboard_root = keyboards[0].find("hierarchy")
    keyboard = _hierarchy(keyboard_root) if keyboard_root is not None else None
    if keyboard and not keyboard.sole_package:
        return None
    keys = [n for n in keyboard.nodes if _search_key(n)] if keyboard else []
    if not keys and allow_unidentified_key and _window_at_point(windows, owner, field.center):
        if not keyboard or not any(_different_action_key(n) for n in keyboard.nodes):
            return app, None  # Caller must corroborate this editor with the live IME service.
    if len(keys) != 1:
        return None
    key = keys[0]
    x, y = key.center
    if any(n.clickable and n.contains(x, y) and key.path[:len(n.path)] != n.path
           for n in keyboard.nodes):
        return None
    if not _window_at_point(windows, keyboards[0], key.center):
        return None
    return app, key.center
