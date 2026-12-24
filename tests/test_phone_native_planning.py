"""Offline text decisions, Android evidence and the boundary with visual planning."""
import json
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from core.settings import Limits, ModelSettings, SafetySettings, Settings
from mobile.adb import ADB
from mobile.desktop import read_desktop_state
from mobile.device import MobileRuntime
from models.base import DeferredVisionModel, Reply
from models.remote import RemoteVisionModel
from phone_agent.control import ChatControl, ChatHalted
from phone_agent.loop import PhoneChat
from phone_search_plan import skill_review
from runtime.policy import SafetyViolation
from tasks.runner import run_tasks
from test_phone_app_open import APP, PACKAGE, AppDevice
from test_phone_chat_runtime import guard_verdict, make_decision
from test_phone_home_state import HOME, READER, activity, device_with_states, focused, launcher_tree, visible


def plan(action="recents", *, done=True, args=None, risks=()):
    return Reply(json.dumps({"step": dict(move=dict(action=action, args=args or {}),
                                          on_success="finish" if done else "continue",
                                          confidence=1., risks=risks)}), 0, {})


def phone(*states):
    device = device_with_states(*states)
    device.recents = Mock(side_effect=lambda: device.calls.append("recents"))
    device.foreground_package = Mock(return_value="example.reader")
    device.resolve_launchable_app = Mock(return_value=None)
    return device


def execute(device, model, goal, steps, *, forbidden=(), control=None, budget=1):
    settings = Settings(limits=Limits(max_steps=budget), safety=SafetySettings(extra_forbidden=list(forbidden)))
    chat = PhoneChat(goal, [], control or ChatControl(), pytest.fail, on_step=steps.append)
    result, = run_tasks(device, model, model, settings, phone_chat=chat)
    return result


@pytest.mark.parametrize("goal", ["打开多任务", "查看后台", "显示最近使用的应用", "Show the app switcher"])
def test_gateway_sends_one_text_request_and_no_images(monkeypatch, goal):
    device, steps = phone("away", "recents"), []
    config = ModelSettings(name="offline", api_key_env="TEST_TEXT_ONLY_KEY")
    monkeypatch.setenv(config.api_key_env, "offline")
    gateway = RemoteVisionModel(config, client=Mock())
    gateway._post = Mock(return_value=plan())
    model = DeferredVisionModel(lambda: gateway)
    assert execute(device, model, goal, steps)["status"] == "completed"
    gateway._post.assert_called_once()
    request = gateway._post.call_args.args[0]
    part, = request["messages"][1]["content"]
    context = json.loads(part["text"])
    assert part["type"] == "text" and "screen" not in context
    assert context["goal"] == goal and context["foreground_package"] == "example.reader"
    assert context["tools"]["recents"]
    if goal == "打开多任务":
        assert context["unresolved_app_names"] == ["多任务"]
    schema = request["response_format"]["json_schema"]["schema"]
    assert "Recents" in schema["$defs"] and "Tap" not in schema["$defs"]
    assert device.calls == ["recents"] and not device.held
    assert steps[-1]["status"] == "verified" and steps[-1]["effect"] == "matched"
    device.screenshot.assert_not_called()


def test_native_recents_state_is_already_satisfied_without_toggling():
    device = phone("recents")
    device.read_ui_tree = Mock(side_effect=AssertionError("Unexpected UI tree read"))
    model = Mock(supports_text_planning=True)
    model.decide.return_value = plan()
    assert execute(device, model, "查看后台", [])["status"] == "completed"
    assert not device.calls
    device.screenshot.assert_not_called()


def test_locked_device_never_toggles_recents():
    device = phone("locked")
    model = Mock(supports_text_planning=True)
    model.decide.return_value = plan()
    with pytest.raises(ChatHalted, match="已锁定"):
        execute(device, model, "显示任务切换器", [])
    assert not device.calls


@pytest.mark.parametrize(("before", "after"), [
    ("away", "launcher_package"),
    ("away", "launcher"),
    ("launcher_package", "launcher_package"),
    ("launcher", "launcher"),
])
def test_oem_launcher_recents_completes_without_ui_tree_or_vision(before, after):
    device, control, steps = phone(before, after, after, after), ChatControl(), []
    control.wait = Mock()
    device.read_ui_tree = Mock(side_effect=AssertionError("Unexpected UI tree read"))
    model = Mock(supports_text_planning=True)
    model.decide.return_value = plan()
    assert execute(device, model, "打开多任务", steps, control=control)["status"] == "completed"
    assert device.calls == ["recents"]
    assert steps[-1]["status"] == "verified" and steps[-1]["effect"] == "matched"
    device.screenshot.assert_not_called()


def test_unverified_key_does_not_retry_or_capture():
    device, control, steps = phone("away", *(["unknown"] * 7)), ChatControl(), []
    control.wait = Mock()
    model = Mock(supports_text_planning=True)
    model.decide.return_value = plan()
    with pytest.raises(ChatHalted, match="未能确认"):
        execute(device, model, "查看后台", steps, control=control)
    assert device.calls == ["recents"] and steps[-1]["status"] == "unverified"
    device.screenshot.assert_not_called()


@pytest.mark.parametrize("failure", ["forbidden", "risk", "cancel", "unavailable", "coordinates"])
def test_text_planner_cannot_bypass_authorization_or_supply_coordinates(failure):
    device, control = phone("away"), ChatControl()
    model = Mock(supports_text_planning=True)
    model.decide.return_value = plan()
    model.review_text.return_value = skill_review(allow=False)
    error = SafetyViolation
    if failure == "risk":
        model.decide.return_value = plan(risks=["privacy"])
    if failure == "cancel":
        model.decide.side_effect = lambda *_: (control.stop(), plan())[1]
        error = ChatHalted
    if failure == "unavailable":
        device.recents = None
        error = ValidationError
    if failure == "coordinates":
        model.decide.return_value = plan("tap", args={"x": 1, "y": 1})
        error = ValidationError
    with pytest.raises(error):
        execute(device, model, "查看后台", [], forbidden=["不要切换页面"] if failure == "forbidden" else [],
                control=control)
    assert model.review_text.call_count == int(failure == "forbidden")
    assert not device.calls


def test_compound_goal_observes_only_after_verified_navigation():
    device, steps = phone("away", "recents"), []
    device.screenshot = Mock(return_value=device.screen)
    model = Mock(supports_text_planning=True)
    model.decide.side_effect = [plan(done=False), make_decision("stop", "需要更多信息。")]
    goal = "帮我看看最近打开的应用有哪些"
    assert execute(device, model, goal, steps, budget=2)["status"] == "stopped"
    first, second = model.decide.call_args_list
    assert first.args[0] is None and second.args[0] == device.screen
    assert second.args[1]["goal"] == goal and second.args[1]["tool_evidence"][0]["action"] == "recents"
    assert device.calls == ["recents"]
    device.screenshot.assert_called_once()


def test_text_request_for_visual_context_keeps_step_budget():
    device, steps = phone(), []
    device.foreground_package.side_effect = ["example.first", "example.second"]
    device.screenshot = Mock(return_value=device.screen)
    model = Mock(supports_text_planning=True)
    model.decide.side_effect = [Reply('{"step":{"action":"observe"}}', 0, {}), make_decision("stop", "信息不足。")]
    assert execute(device, model, "描述页面", steps)["status"] == "stopped"
    assert {s["number"] for s in steps} == {1}
    first, second = model.decide.call_args_list
    assert first.args[1]["foreground_package"] == "example.first"
    assert second.args[1]["foreground_package"] == "example.second"
    assert not device.calls
    device.screenshot.assert_called_once()


@pytest.mark.parametrize(("task", "expected"), [(10, "recents"), (11, "away")])
def test_android_recents_task_must_be_resumed_and_focused(task, expected):
    activities = f"* Task{{dc #{task} type=recents}}\n{activity(READER)}\n  mKeyguardShowing=false"
    adb = Mock(spec=ADB)
    data = {"android.intent.category.HOME": HOME, "activities": activities, "displays": focused(READER)}
    adb.command.side_effect = lambda *cmd: data[cmd[-1]].encode()
    assert read_desktop_state(adb, query="recents").kind == expected
    assert any("resolve-activity" in c.args for c in adb.command.call_args_list) == (task != 10)


def test_mobile_runtime_sends_only_the_system_app_switch_key():
    adb = Mock(spec=ADB)
    MobileRuntime(adb).recents()
    adb.command.assert_called_once_with("shell", "input", "keyevent", "KEYCODE_APP_SWITCH")


def test_model_can_choose_home_for_a_paraphrase():
    device = phone("away", "launcher")
    model = Mock(supports_text_planning=True)
    model.decide.return_value = plan("home")
    assert execute(device, model, "带我去手机主屏", [])["status"] == "completed"
    assert device.calls == ["home"]
    device.screenshot.assert_not_called()


def test_model_launch_binds_the_app_and_uses_text_authorization():
    device = AppDevice()
    device.screenshot = Mock(side_effect=AssertionError("Native launch requested pixels"))
    model = Mock(supports_text_planning=True)
    model.decide.return_value = plan("launch_app", args=dict(app_name=APP, verification="foreground"))
    model.review_text.return_value = skill_review()
    assert execute(device, model, f"帮我切到{APP}", [])["status"] == "completed"
    assert device.calls == [("launch", PACKAGE)]
    model.review_text.assert_called_once()


def test_visual_planner_can_use_the_same_recents_action_and_receipt():
    device = phone("away", "recents")
    device.screenshot = Mock(return_value=device.screen)
    model = Mock(supports_text_planning=True)
    model.decide.side_effect = [
        Reply('{"step":{"action":"observe"}}', 0, {}),
        make_decision("recents", "显示最近任务。"),
        make_decision("finish", "已显示最近任务。"),
    ]
    model.review.return_value = guard_verdict(False, "允许系统导航。")
    assert execute(device, model, "如果没有弹窗就显示最近任务", [], budget=2)["status"] == "completed"
    assert device.calls == ["recents"]
    assert model.decide.call_args.args[1]["tool_evidence"][0]["action"] == "recents"
    model.review.assert_called_once()


@pytest.mark.parametrize("after", ["away", "covered", "locked"])
def test_recents_fails_when_device_stays_in_app_or_blocked(after):
    device = phone("away", *([after] * 8))
    model = Mock(supports_text_planning=True)
    model.decide.return_value = plan()
    control = ChatControl()
    control.wait = Mock()
    with pytest.raises(ChatHalted):
        execute(device, model, "显示最近任务", [], control=control)
    assert device.calls == ["recents"]
