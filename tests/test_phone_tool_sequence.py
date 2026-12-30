"""Run native tool plans through the same entry point as the phone dashboard."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from core.settings import Limits, SafetySettings, Settings
from models.base import Reply
from phone_agent.control import ChatControl, ChatHalted
from phone_agent.loop import Orchestrator, PhoneChat
from phone_agent.ui_evidence import bind_ui_control
from phone_search_plan import search_plan, skill_review
from runtime.policy import SafetyViolation
from tasks.runner import run_tasks
from test_phone_app_open import APP, LAUNCHER
from test_phone_chat_runtime import frame, guard_verdict
from test_phone_native_planning import plan as native_plan
from test_phone_skill_registry import QUERY, native_phone
from test_phone_ui_tree import PKG, button, editor, tree, view
from test_phone_verification import goal_review


OPEN = dict(tool="open_app", name=APP)
FOCUS = dict(tool="tap_ui", target="search_input")
TYPE = dict(tool="type_text", text=QUERY)
ENTER = dict(tool="press", key="enter")
SEARCH = dict(tool="search", query=QUERY)
GOAL = f"打开{APP}，搜索{QUERY}"


def plan(*calls, done=True, visual=False):
    step = dict(move=dict(action="tool_sequence", args=dict(steps=calls)),
                confidence=1., risks=[], on_success="finish" if done else "continue")
    if visual:
        step["observed_effect"] = None
    return Reply(json.dumps(dict(step=step)), 0, {}, "normalized_1000")


def setup_turn(*calls, goal=GOAL, done=True, visual=False):
    device = native_phone()
    if OPEN in calls:
        device.foreground = LAUNCHER
    device.foreground_window = Mock(return_value=b"main")
    control = ChatControl()
    control.wait = Mock()
    model = Mock(supports_text_planning=not visual)
    model.decide.return_value = plan(*calls, done=done, visual=visual)
    model.review_text.return_value = skill_review()
    steps = []
    chat = PhoneChat(goal, [], control, pytest.fail, on_step=steps.append, text_input=device.paste)
    return device, model, chat, steps


def execute(device, model, chat, *, budget=5, forbidden=()):
    settings = Settings(limits=Limits(max_steps=budget, settle_seconds=0, max_replans=0),
                        safety=SafetySettings(extra_forbidden=list(forbidden)))
    result, = run_tasks(device, model, model, settings, phone_chat=chat)
    return result


@pytest.mark.parametrize("visual", [False, True])
def test_four_tools_one_plan_one_authorization_no_intermediate_visual_requests(visual):
    calls = [OPEN, FOCUS, TYPE, ENTER]
    device, model, chat, steps = setup_turn(*calls, visual=visual)
    device.focused = False
    result = execute(device, model, chat, budget=4)
    assert result["status"] == "completed" and "结果" in result["reason"]
    assert device.calls == [("launch", PKG), "focus", "text", "ime"] and not device.held
    model.decide.assert_called_once()
    model.review_text.assert_called_once()
    assert model.review_text.call_args.args[0]["candidate"]["move"]["args"]["steps"] == calls
    model.review.assert_not_called()
    assert device.screenshot.call_count == int(visual)
    assert {s["number"]: s["action"] for s in steps if s["status"] == "verified"} == {
        1: "launch_app", 2: "tap", 3: "text", 4: "search"}
    assert QUERY not in repr(steps)


@pytest.mark.parametrize("grouped", [False, True])
def test_same_launch_and_search_need_half_the_model_requests_when_grouped(grouped):
    device, model, chat, _ = setup_turn(OPEN, SEARCH)
    if not grouped:
        model.decide.side_effect = [
            native_plan("launch_app", done=False, args=dict(app_name=APP, verification="foreground")),
            search_plan(QUERY, APP),
        ]
    assert execute(device, model, chat)["status"] == "completed"
    assert device.calls == [("launch", PKG), "text", "ime"]
    assert model.decide.call_count == model.review_text.call_count == (1 if grouped else 2)
    assert device.screenshot.call_count == (0 if grouped else 1)
    model.review.assert_not_called()


def test_open_search_shares_the_registered_search_skill_and_submission_history():
    device, model, chat, steps = setup_turn(OPEN, SEARCH, goal=GOAL + "，再看看结果", done=False)
    model.decide.side_effect = [model.decide.return_value, search_plan(QUERY)]
    with pytest.raises(ChatHalted, match="已经提交"):
        execute(device, model, chat)
    assert device.calls == [("launch", PKG), "text", "ime"]
    model.review_text.assert_called_once()
    context = model.decide.call_args.args[1]
    assert context["tool_evidence"][-1]["result"]["page"] == "search_results"
    assert context["actions"] == [dict(number=2, skill="tool_sequence", operations=["launch_app", "text", "ime_search"])]
    assert steps[-1]["number"] == 3 and QUERY not in repr(steps)


def test_enter_stops_on_suggestions_and_never_retypes_or_resubmits():
    device, model, chat, _ = setup_turn(TYPE, ENTER)
    original = device.read_ui_tree
    device.read_ui_tree = lambda: tree(editor(QUERY), view("搜索建议")) if device.page == "results" else original()
    model.review.return_value = goal_review("replan", "仅见搜索建议。")
    with pytest.raises(ChatHalted, match="仅见搜索建议"):
        execute(device, model, chat)
    assert device.calls == ["text", "ime"]


@pytest.mark.parametrize("failure", ["wrong_text", "lost_focus", "window", "new_dialog", "stop", "conversation", "wrong_app"])
def test_broken_chain_never_dispatches_the_rest(failure):
    device, model, chat, steps = setup_turn(FOCUS, TYPE, ENTER)
    device.focused = False
    if failure == "conversation":
        device.field_id = "message"
        model.decide.return_value = plan(dict(tool="tap_ui", target="message"), TYPE, ENTER)

    def observe(step):
        steps.append(step)
        if step["status"] == "verified" and step["action"] == "tap":
            if failure == "lost_focus":
                device.focused = False
            elif failure == "stop":
                chat.control.request_stop()
            elif failure == "wrong_app":
                device.foreground = "another.app"
            elif failure == "new_dialog":
                device.foreground_window.return_value = b"dialog"
        if step["status"] == "executing" and step["action"] == "text" and failure == "window":
            device.foreground_window.return_value = b"dialog"
        if step["status"] == "executed" and step["action"] == "text" and failure == "wrong_text":
            device.value = QUERY[:-1]

    chat.on_step = observe
    with pytest.raises(ChatHalted):
        execute(device, model, chat)
    assert device.calls == (["focus", "text"] if failure == "wrong_text" else ["focus"])
    assert QUERY not in repr(steps) and not device.held


@pytest.mark.parametrize("bad", [
    [], [OPEN, dict(tool="shell", cmd="unknown")], [OPEN, {**FOCUS, "x": 4}],
    [OPEN, dict(tool="press", key="power")], [FOCUS] * 9,
])
def test_schema_rejects_unbounded_unknown_or_untyped_calls(bad):
    device, model, chat, _ = setup_turn(*bad)
    with pytest.raises(ValidationError):
        execute(device, model, chat)
    assert not device.calls
    model.review_text.assert_not_called()


@pytest.mark.parametrize("tail", [
    [ENTER], [FOCUS, dict(tool="type_text", text="模型补写")], [dict(tool="tap_ui", target="付款")],
    [dict(tool="press", key="home"), FOCUS], [SEARCH, FOCUS], [dict(tool="open_app", name="另一个应用")],
])
def test_invalid_tail_is_rejected_before_launch(tail):
    device, model, chat, _ = setup_turn(OPEN, *tail)
    with pytest.raises(ChatHalted):
        execute(device, model, chat)
    assert not device.calls
    model.review_text.assert_not_called()


def test_preflight_budget_authorization_and_unavailable_tools():
    device, model, chat, _ = setup_turn(OPEN, SEARCH)
    with pytest.raises(ChatHalted, match="剩余步数"):
        execute(device, model, chat, budget=1)
    model.review_text.assert_not_called()
    model.review_text.return_value = skill_review(allow=False)
    with pytest.raises(SafetyViolation):
        execute(device, model, chat)
    settings = Settings(safety=SafetySettings(extra_forbidden=["禁止提交"]))
    agent = Orchestrator(device, model, model, settings, chat)
    assert "tool_sequence" not in agent.skills.descriptions()
    with pytest.raises(ValidationError):
        agent.run()
    assert not device.calls and not device.held


def test_no_enter_when_new_window_reuses_the_same_editor_or_search_key_disappears():
    for failure in ("before", "dispatch", "missing"):
        device, model, chat, _ = setup_turn(TYPE, ENTER)
        if failure == "missing":
            device.ime = False

        def change_window(step):
            if ((failure == "before" and step["action"] == "text" and step["status"] == "verified")
                    or (failure == "dispatch" and step["action"] == "search" and step["status"] == "executing")):
                device.foreground_window.return_value = b"new"

        chat.on_step = change_window
        with pytest.raises(ChatHalted):
            execute(device, model, chat)
        assert device.calls == ["text"]


def test_delayed_control_after_launch_and_exact_field_hint():
    device, model, chat, _ = setup_turn(OPEN, dict(tool="tap_ui", target="书名"), TYPE,
                                        goal=f"打开{APP}，点书名输入框并输入{QUERY}")
    device.focused = False
    first = True

    def read():
        nonlocal first
        if first:
            first = False
            return tree(view("加载中"))
        return tree(editor(device.value, hint="书名", clickable="true", focused=str(device.focused).lower()))

    device.read_ui_tree = read
    result, = run_tasks(device, model, model, Settings(), phone_chat=chat)
    assert result["status"] == "completed" and device.calls == [("launch", PKG), "focus", "text"]
    device.screenshot.assert_not_called()
    model.review.assert_not_called()


def test_tap_resolves_unique_label_or_id_and_verifies_next_page_before_a_system_key():
    calls = [dict(tool="tap_ui", target="设置"), dict(tool="press", key="home")]
    device, model, chat, _ = setup_turn(*calls, goal="点击设置，然后回到桌面")
    device.read_ui_tree = lambda: (tree(view("设置", resource_id="toolbar_title"))
                                   if device.calls else tree(button("设置")))
    device.tap_ui_target = lambda x, y: device.calls.append((x, y))
    device.desktop_state = Mock(side_effect=[SimpleNamespace(kind="away"), SimpleNamespace(kind="launcher")])
    result = execute(device, model, chat)
    assert result["status"] == "completed" and device.calls == [(55, 40), "home"]
    device.screenshot.assert_not_called()
    model.review.assert_not_called()
    assert bind_ui_control(tree(button("设置")), PKG, PKG + ":id/nav_button").locally_actionable
    duplicate = tree(button("设置"), button("设置", bounds="[110,10][210,70]"))
    assert bind_ui_control(duplicate, PKG, "设置") is None
    assert bind_ui_control(duplicate, PKG, "nav_button") is None


def test_system_key_then_launch_keeps_step_numbers_and_binds_the_new_package():
    device, model, chat, steps = setup_turn(dict(tool="press", key="home"), OPEN, SEARCH, goal="先返回桌面，再" + GOAL)
    device.foreground = "example.first"
    device.desktop_state = Mock(side_effect=[SimpleNamespace(kind="away"), SimpleNamespace(kind="launcher")])

    def home():
        device.calls.append("home")
        device.foreground = LAUNCHER

    device.home = home
    assert execute(device, model, chat, budget=3)["status"] == "completed"
    assert device.calls == ["home", ("launch", PKG), "text", "ime"]
    assert {s["number"]: s["action"] for s in steps if s["status"] == "verified"} == {
        1: "home", 2: "launch_app", 3: "search"}
    model.decide.assert_called_once()
    model.review_text.assert_called_once()
    device.screenshot.assert_not_called()


def test_unknown_navigation_needs_visual_approval_and_back_needs_result_evidence():
    device, model, chat, _ = setup_turn(dict(tool="tap_ui", target="关于手机"), goal="点击关于手机")
    device.read_ui_tree = lambda: tree(button("关于手机"))
    model.review.return_value = guard_verdict(False, "目标会提交表单。", navigation_only=False)
    with pytest.raises(SafetyViolation):
        execute(device, model, chat)
    assert not device.calls
    device, model, chat, _ = setup_turn(dict(tool="press", key="back"), goal="退回上一层界面")
    device.back = lambda: (device.calls.append("back"), setattr(device, "screen", frame("blue")))
    model.review.return_value = goal_review()
    assert execute(device, model, chat)["status"] == "completed" and device.calls == ["back"]
    assert model.review.call_args.args[2]["goal_check"]["compare_with_before"]
