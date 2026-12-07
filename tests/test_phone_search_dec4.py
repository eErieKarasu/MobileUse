"""Synthetic alternatives for the incomplete December 4 reports, using the Dashboard worker.

08:26 recorded the entry tap at (1585, 159), a multiline IME and failed form
review. 08:36 recorded a live connection and mixed keyboard visibility. Neither
log contains a complete view hierarchy or all flags. The UI trees, individual
flag values, connection IDs and all subsequent outcomes below are test inputs.
"""
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from mobile.device import MobileRuntime
from models.base import ModelError
from phone_agent.search_visual import SEARCH_FOCUS_REVIEW
from phone_agent.verification import GOAL_REVIEW
from test_dashboard_chat import await_status
from test_mobile_ime_search import DUMP_WINDOWS, KEYBOARD, snapshot as window_dump
from test_mobile_search_editor import PKG, SERVICE, filtered, hidden_keyboard
from test_phone_search_acceptance import ReportedEditor, start_dashboard
from test_phone_search_recovery import QUERY
from test_phone_ui_tree import button, editor, tree, view
from test_phone_verification import goal_review


PACKAGE = "com.xingin.xhs"
MULTILINE = SERVICE.replace("0x80001", "0x20001")
MIXED = SERVICE.replace("mWindowVisible=true", "mWindowVisible=false")
ONLY_VIEW_SHOWN = hidden_keyboard().replace("mIsInputViewShown=false", "mIsInputViewShown=true")


class DecemberSearchPhone(ReportedEditor):
    def __init__(self, report, *, focus_known, starts_on_feed):
        report = report.replace(PKG, PACKAGE)
        super().__init__(report)
        self.foreground = self.resolved = self.opened = PACKAGE
        self.page = "home" if starts_on_feed else "input"
        self.focused = focus_known
        self.value = "旧的搜索词"
        self.report = filtered(report)
        self.adb.command.side_effect = lambda *args: b"" if self.page == "home" else self.report
        runtime = MobileRuntime(self.adb)
        self.search_editor_snapshot = runtime.search_editor_snapshot
        self.search_receiver_snapshot = getattr(runtime, "search_receiver_snapshot", runtime.search_editor_snapshot)

    def foreground_window(self, package):
        assert package == PACKAGE
        return self.page.encode()

    def read_ui_tree(self):
        if self.page == "home":
            return tree(button("搜索", package=PACKAGE, resource_id=f"{PACKAGE}:id/home_search_icon",
                               bounds="[1485,129][1685,189]"))
        if self.page == "results":
            return tree(view("搜索结果", package=PACKAGE))
        if self.focused:
            self.read_values.append(self.value)
        field = editor(self.value, package=PACKAGE, resource_id=f"{PACKAGE}:id/search_input",
                       focused=str(self.focused).lower(), showing_hint_text="false", bounds="[16,40][266,82]")
        return tree(field, button("搜索", package=PACKAGE, bounds="[277,40][337,82]"))

    def tap_ui_target(self, x, y):
        if self.page == "home":
            assert self.held and (x, y) == (1585, 159)
            self.calls.append("entry")
            self.page = "input"
        else:
            super().tap_ui_target(x, y)

    def prepare_replacement(self, serial):
        def replace(value):
            assert self.focused and self.value == "旧的搜索词"
            self.calls.append("select all")
            self.value = ""
            self.paste(serial, value)
        return replace


@pytest.mark.parametrize(("report", "starts_on_feed", "focus_known", "switch_after_paste"), [
    pytest.param(MULTILINE, True, True, False, id="0826-bound-multiline"),
    pytest.param(MULTILINE, True, False, False, id="0826-focus-missing"),
    pytest.param(MIXED, False, True, False, id="0836-bound-mixed-visibility"),
    pytest.param(MIXED, False, False, False, id="0836-focus-missing"),
    pytest.param(ONLY_VIEW_SHOWN, False, True, False, id="0836-only-input-view-shown"),
    pytest.param(MIXED, False, True, True, id="0836-connection-replaced"),
])
def test_dec4_search_with_unavailable_form_reviewer(tmp_path, monkeypatch, report, starts_on_feed,
                                                    focus_known, switch_after_paste):
    device = DecemberSearchPhone(report, focus_known=focus_known, starts_on_feed=starts_on_feed)
    planner, guard = Mock(), Mock()
    planner.decide.side_effect = ModelError("合成的搜索入口定位服务故障")
    form_reviews = []

    def review(screen, candidate, context, timeout):
        binding = context["_model_binding"]
        if binding is GOAL_REVIEW:
            assert device.page == "results" and device.value == QUERY
            assert screen.image().getpixel((30, 150)) == (221, 230, 236)
            return goal_review(reason="结果列表和完整原词可见。")
        form_reviews.append(binding)
        raise ModelError("合成的搜索表单审查服务故障")

    def after_step(step):
        if switch_after_paste and step["status"] == "executing" and step.get("observation") == "点击搜索按钮":
            device.report = device.report.replace(b"StartedInputConnection active 459b", b"StartedInputConnection active 4abc")

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda ctrl, _: ctrl.check(), 4,
                             prepare_search_replacement=device.prepare_replacement, after_step=after_step)
    result = replay.finished.result(timeout=5)
    submitted = focus_known and not switch_after_paste
    status = "completed" if submitted else "stopped"
    assert result["status"] == status, result.get("reason")
    steps = await_status(replay.chat, status)["execution"]["steps"]
    expected = (["entry"] if starts_on_feed else []) + (["select all", "text"] if focus_known else [])
    assert device.calls == expected + (["submit"] if submitted else [])
    receipts = (["打开搜索入口"] if starts_on_feed else []) + (["全选并粘贴搜索词"] if focus_known else [])
    assert [receipt for step in steps for receipt in step.get("receipts", [])] == (
        receipts + (["点击搜索按钮"] if submitted else []))
    assert any(step["action"] == "search" and step["status"] == "verified" for step in steps) == submitted
    assert sum(call.args[2]["_model_binding"] is GOAL_REVIEW for call in guard.review.call_args_list) == int(submitted)
    if switch_after_paste:
        assert b"StartedInputConnection active 4abc" in device.report
    if focus_known:
        assert QUERY in device.read_values and form_reviews == []
        planner.decide.assert_not_called()
    else:
        assert device.value == "旧的搜索词"
        assert form_reviews or planner.decide.called
        assert all(binding is SEARCH_FOCUS_REVIEW for binding in form_reviews)
        assert all(call.args[1]["stage"] == "locate_search_entry" for call in planner.decide.call_args_list)


def test_dashboard_anonymous_multiline_editor_inside_android_searchview(tmp_path, monkeypatch):
    device = DecemberSearchPhone(MULTILINE, focus_known=True, starts_on_feed=True)
    native_tree = device.read_ui_tree

    def read_tree():
        if device.page != "input":
            return native_tree()
        device.read_values.append(device.value)
        search = view(package=PACKAGE, **{"class": "android.widget.SearchView"}, bounds="[10,35][345,91]")
        search.append(editor(device.value, package=PACKAGE, resource_id="", bounds="[16,40][266,82]"))
        search.append(button("搜索", package=PACKAGE, bounds="[277,40][337,82]"))
        return tree(search)

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results" and device.value == QUERY
            return goal_review()
        raise ModelError("输入前的独立审查不可用")

    device.read_ui_tree = read_tree
    planner, guard = Mock(), Mock()
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda c, _: c.check(), 4,
                             prepare_search_replacement=device.prepare_replacement)
    assert replay.finished.result(timeout=5)["status"] == "completed"
    assert device.calls == ["entry", "select all", "text", "submit"]
    guard.review.assert_called_once()
    planner.decide.assert_not_called()


@pytest.mark.parametrize("field", ["search", "anonymous", "covered", "app button", "button covered before tap"])
def test_dashboard_finds_search_receiver_behind_an_opaque_keyboard(tmp_path, monkeypatch, field):
    device = DecemberSearchPhone(MULTILINE, focus_known=True, starts_on_feed=False)
    runtime = MobileRuntime(device.adb)
    device.read_ui_tree = lambda: tree(view(package=KEYBOARD))
    device.read_focused_app_editor = runtime.read_focused_app_editor
    device.read_ime_search_editor = runtime.read_ime_search_editor
    device.prepare_bound_ime_search = runtime.prepare_bound_ime_search
    reads = []
    covered_point = False

    def command(*args):
        if args == DUMP_WINDOWS:
            root = window_dump(package=PACKAGE, query=device.value, label="", key_class="android.view.View", key_id="")
            focused = root.find(".//window[@type='TYPE_APPLICATION']/hierarchy/node")
            if field != "anonymous":
                focused.set("resource-id", f"{PACKAGE}:id/search_input")
            if "button" in field:
                focused.set("bounds", "[0,0][63,25]")
                hierarchy = root.find(".//window[@type='TYPE_APPLICATION']/hierarchy")
                hierarchy.append(button("搜索", package=PACKAGE, bounds="[66,0][99,25]"))
                if covered_point:
                    ET.SubElement(root.find("display"), "window", type="TYPE_SYSTEM", layer="3",
                                  focused="false", bounds="[67,0][99,25]")
            if field == "covered":
                ET.SubElement(root.find("display"), "window", type="TYPE_SYSTEM", layer="3",
                              focused="false", bounds="[0,0][20,20]")
            reads.append(focused.get("text"))
            return ET.tostring(root)
        assert args[0] == "exec-out" and args[1].startswith("dumpsys input_method")
        return device.report

    device.adb.command.side_effect = command
    planner, guard = Mock(), Mock()
    planner.decide.side_effect = ModelError("离线定位不可用")
    def tap(x, y):
        assert device.held and (x, y) == (82, 12) and device.value == QUERY and not covered_point
        device.calls.append("submit")
        device.page = "results"

    def after_step(step):
        nonlocal covered_point
        if field == "button covered before tap" and step.get("observation") == "点击搜索按钮" and step["status"] == "executing":
            covered_point = True

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results" and device.value == QUERY
            return goal_review()
        raise ModelError("离线审查不可用")

    device.tap = tap
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda ctrl, _: ctrl.check(), 4,
                             prepare_search_replacement=device.prepare_replacement, after_step=after_step)
    status = "completed" if field == "app button" else "stopped"
    assert replay.finished.result(timeout=5)["status"] == status
    steps = await_status(replay.chat, status)["execution"]["steps"]
    receipts = [receipt for step in steps for receipt in step.get("receipts", [])]
    typed = field == "search" or "button" in field
    assert device.calls == (["select all", "text"] if typed else []) + (["submit"] if field == "app button" else [])
    assert receipts == (["全选并粘贴搜索词"] if typed else []) + (["点击搜索按钮"] if field == "app button" else [])
    if typed:
        assert reads[0] == "旧的搜索词" and reads[-1] == QUERY
        assert all(not call.args[2].get("before_input") for call in guard.review.call_args_list)
    assert not device.held


def test_dashboard_mixed_visibility_with_labelled_native_readback(tmp_path, monkeypatch):
    from dataclasses import replace
    from perception.text import TextSpan
    from perception.types import Box

    device = DecemberSearchPhone(MIXED, focus_known=True, starts_on_feed=False)
    native_tree = device.read_ui_tree

    def read_tree():
        current = native_tree()
        return replace(current, nodes=tuple(replace(n, text="搜索, " + n.text) if n.focused else n for n in current.nodes))

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results"
            return goal_review()
        pytest.fail("Android already identified the focused search field")

    def read_text(screen, bounds, timeout, **kwargs):
        assert device.calls == ["select all", "text"]
        return TextSpan(text=device.value, bounds=Box(left=16, top=40, right=190, bottom=82), score=.5)

    device.read_ui_tree = read_tree
    planner, guard = Mock(), Mock()
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda ctrl, _: ctrl.check(), 3,
                             prepare_search_replacement=device.prepare_replacement, read_search_text=read_text)
    assert replay.finished.result(timeout=5)["status"] == "completed"
    assert device.calls == ["select all", "text", "submit"]
    guard.review.assert_called_once()


@pytest.mark.parametrize("changed", ["label", "position", "receiver"])
def test_bound_keyboard_key_is_still_current_at_dispatch(changed):
    from mobile.adb import DeviceError
    from test_mobile_ime_search import PACKAGE as APP, QUERY as TERM, device as runtime_for

    windows = window_dump()
    runtime = runtime_for(windows)
    apply_key = runtime.prepare_ime_search(APP, TERM)
    assert callable(apply_key)
    key = windows.find(".//window[@type='TYPE_INPUT_METHOD']/hierarchy/node")
    if changed == "receiver":
        windows.find(".//window[@type='TYPE_APPLICATION']/hierarchy/node").set("resource-id", "other_field")
    elif changed == "position":
        key.set("bounds", "[10,130][30,155]")
    else:
        key.set("content-desc", "发送")
    with pytest.raises(DeviceError, match="搜索键"):
        apply_key()
    assert all(c.args == DUMP_WINDOWS for c in runtime.adb.command.call_args_list)


@pytest.mark.parametrize("switch_window", [True, False])
def test_replacement_remains_bound_when_keyboard_visibility_changes(tmp_path, monkeypatch, switch_window):
    device = DecemberSearchPhone(SERVICE, focus_known=True, starts_on_feed=False)
    device.foreground_window = lambda _: b"new" if switch_window and device.value == QUERY else b"original"
    initial, mixed = device.report, filtered(MIXED.replace(PKG, PACKAGE))
    device.adb.command.side_effect = lambda *_: mixed if device.value == QUERY else initial
    planner, guard = Mock(), Mock()
    guard.review.return_value = goal_review()
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda ctrl, _: ctrl.check(), 4,
                             prepare_search_replacement=device.prepare_replacement)
    status = "stopped" if switch_window else "completed"
    assert replay.finished.result(timeout=5)["status"] == status
    assert device.calls == ["select all", "text"] + ([] if switch_window else ["submit"])
    assert guard.review.call_count == int(not switch_window)


def test_runtime_keeps_an_adapters_existing_snapshot_reader():
    class ReplayRuntime(MobileRuntime):
        def search_editor_snapshot(self, package):
            assert package == PACKAGE
            return "multiline", None, b"replay"

    runtime = ReplayRuntime(Mock())
    assert runtime.search_receiver_snapshot(PACKAGE) == ("multiline", None, b"replay")
    runtime.adb.command.assert_not_called()


def test_two_focused_editors_on_one_accessibility_path_do_not_bind():
    from test_phone_search import SearchDevice, execute

    device = SearchDevice()
    outer = editor(resource_id="search_box")
    outer.append(editor(resource_id="search_input", bounds="[12,17][98,63]"))
    device.read_ui_tree = lambda: tree(outer)
    result = execute(device)
    assert not result.dispatched and not result.submitted and device.calls == []
