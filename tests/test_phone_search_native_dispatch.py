"""Offline pre-paste dispatch checks on two independent reads of an Android app window."""
from dataclasses import replace
import json
from unittest.mock import Mock

import pytest

from models.base import ModelError
from phone_agent.verification import GOAL_REVIEW
from test_dashboard_chat import await_status
from test_mobile_ime_search import KEYBOARD
from test_phone_search_acceptance import start_dashboard
from test_phone_search_dec4 import PACKAGE
from test_phone_search_recovery import QUERY
from test_phone_search_suggestions import SuggestionPhone
from test_phone_ui_tree import tree, view
from test_phone_verification import goal_review


@pytest.mark.parametrize("change", [
    "suggestion rotates", "placeholder rotates", "receiver replaced", "focus lost", "button moved",
    "button covered", "search heading gone", "edited before insertion", "edited after paste",
])
def test_native_search_dispatch_uses_current_form_across_window_reads(tmp_path, monkeypatch, change):
    device = SuggestionPhone()
    device.page = "home"
    insert_only = change == "edited before insertion"
    if insert_only or change == "placeholder rotates":
        device.value = ""
    app_tree = device.read_ui_tree
    device.read_ui_tree = lambda: tree(view(package=KEYBOARD)) if device.page == "input" else app_tree()
    dispatching = False
    changed_reads = []
    chip, = tree(view("拼豆图纸", package=PACKAGE, bounds="[16,222][140,258]")).nodes

    def app_window(package, point):
        assert package == PACKAGE
        current = app_tree()
        current = replace(current, nodes=(*current.nodes, replace(chip, path=(3,))))
        if change == "receiver replaced":
            current = replace(current, nodes=tuple(replace(n, resource_id="first_field") if n.focused else n
                                                   for n in current.nodes))
        if change == "placeholder rotates" and "text" not in device.calls:
            current = replace(current, nodes=tuple(replace(n, text="热门拼豆图纸", hint="热门拼豆图纸", showing_hint=True)
                                                   if n.focused else n for n in current.nodes))
        if not dispatching or point is None or device.page != "input":
            return current
        changed_reads.append(point)
        if change == "button covered":
            return None  # read_focused_app_editor rejects an occluded point.
        nodes = []
        for node in current.nodes:
            if node.focused:
                if change == "receiver replaced":
                    node = replace(node, resource_id="another_field")
                elif change == "focus lost":
                    node = replace(node, focused=False)
                elif change == "placeholder rotates" and "text" not in device.calls:
                    node = replace(node, hint="新的热门词", text="新的热门词", showing_hint=True)
                elif insert_only or (change == "edited after paste" and "text" in device.calls):
                    device.value = "刚输入的其他文字"
                    node = replace(node, text=device.value, showing_hint=False)
            elif node.text == "搜索" and change == "button moved":
                node = replace(node, bounds=(315, 50, 360, 85))
            elif node.text == "猜你想搜" and change == "search heading gone":
                node = replace(node, text="其他功能")
            elif node.text == "拼豆图纸" and change == "suggestion rotates":
                node = replace(node, text="新推荐词")
            nodes.append(node)
        return replace(current, nodes=tuple(nodes))

    def at_dispatch(step):
        nonlocal dispatching
        if step["status"] == "executing" and step.get("observation") in {"全选并粘贴搜索词", "输入搜索词"}:
            dispatching = True

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results" and device.value == QUERY
            return goal_review()
        raise ModelError("The synthetic reviewer has no evidence of a current search form.")

    device.read_focused_app_editor = app_window
    planner, guard = Mock(), Mock()
    guard.review.side_effect = review
    def prepare_replacement(serial):
        def replace_text(value):
            device.calls.append("select all")
            device.value = ""
            device.paste(serial, value)
        return replace_text

    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda c, _: c.check(), 3,
                             prepare_search_replacement=None if insert_only else prepare_replacement, after_step=at_dispatch)
    result = replay.finished.result(timeout=6)
    assert changed_reads and dispatching
    succeeded = change in {"suggestion rotates", "placeholder rotates"}
    status = "completed" if succeeded else "stopped"
    assert result["status"] == status, result
    actions = ["entry"]
    receipt = ["打开搜索入口"]
    if succeeded:
        actions.extend(["select all", "text", "submit"])
        guard.review.assert_called_once()
        receipt.extend(["全选并粘贴搜索词", "点击搜索按钮"])
    elif change == "edited after paste":
        actions.extend(["select all", "text"])
        receipt.append("全选并粘贴搜索词")
    assert device.calls == actions
    steps = await_status(replay.chat, status)["execution"]["steps"]
    assert [r for step in steps for r in step.get("receipts", [])] == receipt
    if change in {"button covered", "focus lost"}:
        log, = (tmp_path / "logs" / "phone-search").glob("*.jsonl")
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        refusal, = (row for row in rows if row["stage"] == "PRE_PASTE_DISPATCH")
        assert refusal["expected"]["editor_bounds"] == [16, 40, 266, 82]
        if change == "button covered":
            assert refusal["failure_reason"] == "app_controls_unavailable" and refusal["observed"]["editor_bounds"] is None
            assert "无遮挡" in result["reason"]
        else:
            assert refusal["failure_reason"] == "input_focus_lost" and refusal["observed"]["focused"] is False
            assert refusal["observed"]["editor_bounds"] == refusal["expected"]["editor_bounds"]
        assert steps[-1]["evidence"] == result["reason"]


@pytest.mark.parametrize("change", ["right edge", "different row", "different id", "anonymous", "no window"])
def test_resized_field_must_keep_its_native_binding_before_paste(tmp_path, monkeypatch, change):
    device = SuggestionPhone()
    device.page = "home"
    initial_tree = device.read_ui_tree
    resizing = False
    if change == "no window":
        device.foreground_window = lambda _: None

    def read_tree():
        current = initial_tree()
        nodes = []
        for node in current.nodes:
            if node.focused:
                node = replace(node, resource_id="" if change == "anonymous" else PACKAGE + ":id/input")
                if resizing:
                    node = replace(node, bounds=(16, 40, 253, 82))
                    if change == "different row":
                        node = replace(node, bounds=(16, 42, 253, 84))
                    elif change == "different id":
                        node = replace(node, resource_id=PACKAGE + ":id/other_input")
            nodes.append(node)
        return replace(current, nodes=tuple(nodes))

    def at_dispatch(step):
        nonlocal resizing
        if step.get("observation") == "全选并粘贴搜索词" and step["status"] == "executing":
            resizing = True

    def review(screen, candidate, request, timeout):
        assert request["_model_binding"] is GOAL_REVIEW and device.page == "results" and device.value == QUERY
        return goal_review()

    device.read_ui_tree = read_tree
    guard = Mock()
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, Mock(), guard, lambda c, _: c.check(), 3,
                             prepare_search_replacement=device.prepare_replacement, after_step=at_dispatch)
    result = replay.finished.result(timeout=6)
    success = change != "different id"
    assert resizing
    assert result["status"] == ("completed" if success else "stopped"), result
    assert device.calls == (["entry", "select all", "text", "submit"] if success else ["entry"])
    assert guard.review.call_count == int(success)
