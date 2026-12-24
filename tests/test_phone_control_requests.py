"""Exercise system/UI/visual routing through the same task runner as the dashboard."""
from contextlib import contextmanager
from dataclasses import replace
import json
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from mobile.ui_tree import parse_ui_tree
from phone_agent.loop import ChatControl, ChatHalted, PhoneChat
from phone_agent.ui_actions import requested_control
from test_phone_chat_runtime import Device, guard_verdict, make_decision, run
from test_phone_verification import goal_review


class TreeDevice(Device):
    def __init__(self):
        super().__init__()
        self.value = ""
        self.selected = False
        self.password = False
        self.tree_available = True
        self.events = False

    @contextmanager
    def watch_ui_events(self):
        self.events = True
        try:
            yield None
        finally:
            self.events = False

    def foreground_package(self):
        return "example.reader"

    def read_ui_tree(self):
        if not self.tree_available:
            return None
        root = ET.Element("hierarchy")
        defaults = {"package": "example.reader", "enabled": "true", "password": "false", "selected": "false"}
        ET.SubElement(root, "node", {**defaults, "class": "android.widget.EditText", "resource-id": "example.reader:id/query",
                                    "text": self.value, "hint": "搜索", "focused": "true", "bounds": "[0,0][90,20]",
                                    "password": str(self.password).lower()})
        ET.SubElement(root, "node", {**defaults, "class": "android.widget.Button", "resource-id": "example.reader:id/tab",
                                    "text": "书架", "clickable": "true", "selected": str(self.selected).lower(),
                                    "bounds": "[5,21][96,131]"})
        return parse_ui_tree(ET.tostring(root, encoding="utf-8"))

    def type_ascii(self, value):
        assert self.held and self.events
        self.calls.append("text")
        self.value += value

    def tap_ui_target(self, x, y):
        assert self.held and self.events
        self.calls.append(("tap", x, y))
        self.selected = True


def execute(device, goal, model):
    steps = []
    result = run(device, model, PhoneChat(goal, [], ChatControl(), pytest.fail, on_step=steps.append))
    return result, steps


@pytest.mark.parametrize("goal", ["在当前输入框输入「hello」", "在搜索框中输入「hello」", "请点击“书架”。", "进入书架", "切换到书架", "前往书架"])
def test_basic_controls_finish_from_local_evidence_without_any_screenshot(goal):
    device, model = TreeDevice(), Mock()
    device.screenshot = Mock(side_effect=AssertionError("unexpected screenshot"))
    result, steps = execute(device, goal, model)
    assert result["status"] == "completed" and steps[-1]["status"] == "verified"
    assert len(device.calls) == 1 and not device.events and not device.held
    assert "hello" not in repr(steps)
    assert not model.mock_calls


def test_known_password_focus_is_not_a_candidate_for_local_or_visual_input():
    device, model = TreeDevice(), Mock()
    device.password = True
    device.screenshot = Mock(side_effect=AssertionError("unexpected screenshot"))
    with pytest.raises(ChatHalted, match="身份验证"):
        execute(device, "输入「hello」", model)
    assert not device.calls and not model.mock_calls


def test_request_names_a_different_input_field_than_the_focused_one():
    device, model = TreeDevice(), Mock()
    model.decide.return_value = make_decision("stop", "没有找到指定的输入框。")
    result, _ = execute(device, "在备注输入框中输入「hello」", model)
    assert result["status"] == "stopped" and not device.calls
    model.decide.assert_called_once()


def test_single_active_window_can_confirm_input_when_activity_query_is_unavailable():
    device, model = TreeDevice(), Mock()
    device.foreground_package = lambda: None
    device.screenshot = Mock(side_effect=AssertionError("unexpected screenshot"))
    result, _ = execute(device, "输入「hello」", model)
    assert result["status"] == "completed" and device.calls == ["text"] and not model.mock_calls


def test_post_input_tree_loss_falls_back_to_read_only_review_without_retyping():
    device, model = TreeDevice(), Mock()
    def type_and_lose_tree(value):
        device.calls.append("text")
        device.tree_available = False
    device.type_ascii = type_and_lose_tree
    model.review.return_value = goal_review("replan", "当前无法看见输入结果。")
    with pytest.raises(ChatHalted, match="操作已发送"):
        execute(device, "输入「hello」", model)
    assert device.calls == ["text"] and not device.events
    model.decide.assert_not_called()
    model.review.assert_called_once()


def test_input_contradicted_by_the_same_field_stops_without_retyping_or_screenshot():
    device, model = TreeDevice(), Mock()
    device.screenshot = Mock(side_effect=AssertionError("unexpected screenshot"))
    device.type_ascii = lambda value: device.calls.append("text")
    with pytest.raises(ChatHalted, match="输入框"):
        execute(device, "输入「hello」", model)
    assert device.calls == ["text"] and not model.mock_calls


def test_intermediate_tab_selection_does_not_prove_the_requested_book_count():
    device, model = TreeDevice(), Mock()
    def navigate(x, y):
        device.selected = True
        device.calls.append("tap")
    device.tap = navigate
    goal = "点击书架并告诉我有几本书"
    candidate = dict(success_criteria="书架页显示三本书。", candidate_answer="书架上有三本书。")
    decision = make_decision("tap", "进入书架。", {"x": 500, "y": 500}, goal_check=candidate)
    model.decide.return_value = replace(decision, raw=json.dumps({**json.loads(decision.raw), "target": "书架"}))
    model.review.side_effect = [guard_verdict(False, "目标可点击"), goal_review(reason="已核对书架上的三本书。")]
    result, _ = execute(device, goal, model)
    assert result == dict(status="completed", reason="书架上有三本书。") and device.calls == ["tap"]
    context = model.review.call_args.args[2]
    assert context["goal"] == goal and context["tool_evidence"][0]["action"] == "tap"


@pytest.mark.parametrize("goal", ["输入“你好”然后发送", "点击“发布”并告诉我结果", "如果草稿已保存就点击书架",
                                  "点击书架再看看有几本书", "输入文字后返回桌面"])
def test_compound_or_conditional_commands_cannot_become_a_local_literal_action(goal):
    assert requested_control(goal) is None
