from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from mobile.adb import ADB, DeviceError, DeviceOffline
from mobile.device import ForegroundMismatch, MobileRuntime


PACKAGE = "org.example.notes"
KEYBOARD = "org.example.keyboard"
QUERY = "正常穿搭"
DUMP_WINDOWS = ("exec-out", "uiautomator dump --windows /proc/self/fd/1 | cat")
ACTIVITIES = ("shell", "dumpsys", "activity", "activities")


def snapshot(*, package=PACKAGE, query=QUERY, focused=True, password=False, label="搜索",
             key_class="android.widget.Button", key_id="key_pos_ime_action", overlay=False):
    root = ET.Element("displays")
    display = ET.SubElement(root, "display", id="0")
    app = ET.SubElement(display, "window", type="TYPE_APPLICATION", layer="0", focused="true",
                        bounds="[0,0][100,200]")
    node = ET.SubElement(ET.SubElement(app, "hierarchy"), "node",
                         {"class": "android.widget.EditText", "bounds": "[0,0][100,25]", "package": package,
                          "enabled": "true", "password": str(password).lower(), "text": query})
    node.set("focused", str(focused).lower())
    ime = ET.SubElement(display, "window", type="TYPE_INPUT_METHOD", layer="2", focused="false",
                        bounds="[0,100][100,200]")
    ET.SubElement(ET.SubElement(ime, "hierarchy"), "node", {
        "class": key_class, "package": KEYBOARD, "bounds": "[70,165][100,195]", "enabled": "true",
        "clickable": "true", "resource-id": KEYBOARD + ":id/" + key_id, "content-desc": label,
    })
    if overlay:
        ET.SubElement(display, "window", type="TYPE_SYSTEM", layer="3", focused="false",
                      bounds="[50,165][100,200]")
    return root


def device(root, *, foreground=PACKAGE):
    adb = Mock(spec=ADB)

    def command(*args):
        if args == DUMP_WINDOWS:
            return ET.tostring(root, encoding="utf-8") + b"UI hierchary dumped to /proc/self/fd/1"
        if args == ACTIVITIES:
            return f"topResumedActivity=ActivityRecord x {foreground}/.Main".encode()
        assert args in {("shell", "input", "tap", "85", "180"), ("shell", "input", "keyevent", "KEYCODE_ENTER")}
        return b""
    adb.command.side_effect = command
    return MobileRuntime(adb)


@pytest.mark.parametrize("change", ["none", "connection", "text", "multiline", "hidden", "send", "query"])
def test_anonymous_keyboard_requires_the_same_bound_search_action_at_dispatch(change):
    root = snapshot(key_class="android.view.View", key_id="", label="")
    runtime = device(root)
    runtime.search_editor_snapshot = Mock(return_value=("search", None, b"abc"))
    runtime.search_editor_active = lambda _: True
    editor = runtime.read_ime_search_editor(PACKAGE).nodes[0]
    assert runtime.prepare_ime_search(PACKAGE, QUERY) is None
    send = runtime.prepare_bound_ime_search(PACKAGE, QUERY, editor)
    assert callable(send)
    if change == "none":
        send()
        runtime.adb.command.assert_called_with("shell", "input", "keyevent", "KEYCODE_ENTER")
        return
    if change == "send":
        root.find(".//window[@type='TYPE_INPUT_METHOD']/hierarchy/node").set("content-desc", "发送")
    elif change == "query":
        root.find(".//window[@type='TYPE_APPLICATION']/hierarchy/node").set("text", "其他内容")
    else:
        runtime.search_editor_snapshot.return_value = (
            ("search", None, b"def") if change == "connection" else (change, None, b"abc"))
    with pytest.raises(DeviceError, match="已改变"):
        send()
    assert all(c.args == DUMP_WINDOWS for c in runtime.adb.command.call_args_list)


@pytest.mark.parametrize(("key_class", "key_id"), [
    ("android.widget.Button", "key_pos_ime_action"), ("com.android.inputmethod.keyboard.Key", ""),
])
def test_keyboard_search_uses_the_visible_ime_key_on_the_exact_focused_query(key_class, key_id):
    runtime = device(snapshot(key_class=key_class, key_id=key_id))
    assert runtime.has_ime_search(PACKAGE)
    send = runtime.prepare_ime_search(PACKAGE, QUERY)
    assert callable(send)
    assert [c.args for c in runtime.adb.command.call_args_list] == [DUMP_WINDOWS, DUMP_WINDOWS]
    send()
    assert [c.args for c in runtime.adb.command.call_args_list][-2:] == [
        ACTIVITIES, ("shell", "input", "tap", "85", "180")]


@pytest.mark.parametrize("changes", [
    {"package": "another.app"}, {"focused": False}, {"password": True}, {"label": "发送"},
    {"key_id": "suggestion"}, {"key_id": "toolbar_search"}, {"overlay": True},
])
def test_missing_or_unrelated_keyboard_evidence_never_dispatches(changes):
    runtime = device(snapshot(**changes))
    assert not runtime.has_ime_search(PACKAGE)
    assert runtime.prepare_ime_search(PACKAGE, QUERY) is None
    assert all(call.args == DUMP_WINDOWS for call in runtime.adb.command.call_args_list)


def test_competing_keys_wrong_text_or_unsupported_window_dump_do_not_send_input():
    root = snapshot()
    hierarchy = root.find(".//window[@type='TYPE_INPUT_METHOD']/hierarchy")
    hierarchy.append(ET.fromstring(ET.tostring(hierarchy[0])))
    for xml in (root, snapshot(query="旧关键词"), ET.Element("hierarchy")):
        runtime = device(xml)
        assert runtime.prepare_ime_search(PACKAGE, QUERY) is None
        runtime.adb.command.assert_called_once_with(*DUMP_WINDOWS)


def test_focused_app_tree_from_ime_snapshot_preserves_hint_without_treating_it_as_user_input():
    root = snapshot()
    field = root.find(".//window[@type='TYPE_APPLICATION']/hierarchy/node")
    field.set("hint", QUERY)
    runtime = device(root)
    assert runtime.read_ime_search_editor(PACKAGE).nodes[0].showing_hint is None
    field.set("showing-hint-text", "true")
    tree = runtime.read_ime_search_editor(PACKAGE)
    assert tree.sole_package == PACKAGE and tree.nodes[0].showing_hint is True
    assert runtime.prepare_ime_search(PACKAGE, QUERY) is None


def test_prepared_search_cannot_be_sent_to_another_foreground_app_and_keeps_disconnects_visible():
    runtime = device(snapshot(), foreground="another.app")
    send = runtime.prepare_ime_search(PACKAGE, QUERY)
    with pytest.raises(ForegroundMismatch):
        send()
    runtime.adb.command.assert_called_with(*ACTIVITIES)
    runtime.adb.command.side_effect = DeviceOffline()
    with pytest.raises(DeviceOffline):
        runtime.prepare_ime_search(PACKAGE, QUERY)


@pytest.mark.parametrize("label", ["", "发送"])
def test_editor_readback_does_not_grant_a_keyboard_action(label):
    runtime = device(snapshot(label=label, key_class="android.view.View", key_id=""))
    app = runtime.read_focused_app_editor(PACKAGE)
    assert app.sole_package == PACKAGE and [n.text for n in app.nodes] == [QUERY]
    assert runtime.prepare_ime_search(PACKAGE, QUERY) is None
    assert all(c.args == DUMP_WINDOWS for c in runtime.adb.command.call_args_list)


@pytest.mark.parametrize("condition", ["foreign editor", "password", "second focused window", "covered text",
                                       "button covered", "foreign display"])
def test_editor_readback_requires_the_unobscured_focused_app_on_display_zero(condition):
    root = snapshot(package="another.app" if condition == "foreign editor" else PACKAGE,
                    password=condition == "password")
    display = root.find("display")
    if condition == "foreign display":
        display.set("id", "1")
    if condition in {"second focused window", "covered text", "button covered"}:
        ET.SubElement(display, "window", type="TYPE_SYSTEM", layer="3",
                      focused="true" if condition == "second focused window" else "false",
                      bounds="[65,8][69,17]" if condition == "covered text" else "[60,30][84,45]")
    assert device(root).read_focused_app_editor(PACKAGE, (70, 35)) is None
