"""The only autonomous notification choice is a reviewed, temporary dismissal."""
import json
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image
import pytest

from mobile.adb import DeviceError
from mobile.apps import AppLaunchUnconfirmed
from models.base import Reply
from perception.screenshot import Screenshot
from phone_agent.control import ChatControl, ChatHalted
from phone_agent.permission import DISMISS_REVIEW, dismiss_optional_notification
from phone_agent.reflection import APP_REVIEW
from core.settings import Limits
from test_phone_app_open import APP, COMPOUND_GOAL, AppDevice, PACKAGE, compound_planner, exercise, pre_review
from test_phone_chat_runtime import guard_verdict, make_decision
from test_phone_reflection import reply as app_review


def frame(color="white"):
    data = BytesIO()
    Image.new("RGB", (101, 151), color).save(data, format="PNG")
    return Screenshot.from_png(data.getvalue())


def plan(label="稍后", space="normalized_1000", **fields):
    data = dict(move=dict(action="tap", args=dict(x=500, y=500)), target=label,
                target_bounds=dict(left=200, top=200, right=800, bottom=800),
                observation="普通通知提示", reason="关闭本次提示", confidence=1.0, risks=[], completion_evidence="")
    return Reply(json.dumps({**data, **fields}), 1, {}, space)


def verdict(**fields):
    data = dict(notification_prompt=True, belongs_to_app=True, button_effect="temporary_dismiss",
                button_label="稍后", allow=True, screen_safe=True, target_safe=True, risks=[], resource="none",
                reason="可见稍后按钮", completion_verified=False, same_page=True, target_unchanged=True,
                background_only_change=False)
    return Reply(json.dumps({**data, **fields}), 1, {})


class Turn:
    def __init__(self):
        self.frames = [frame(), frame(), frame()]
        self.device = SimpleNamespace(screenshot=Mock(side_effect=self.frames),
                                      foreground_package=Mock(return_value="example.player"), tap=Mock())
        self.model = SimpleNamespace(decide=Mock(return_value=plan()))
        self.guard = SimpleNamespace(review=Mock(return_value=verdict()))
        self.control = ChatControl()

    def dismiss(self):
        return dismiss_optional_notification(self.device, self.model, self.guard, app_name="播放器",
            expected_package="example.player", context=dict(goal="打开播放器", extra_forbidden=["不要打开通知"]),
            limits=Limits(), remaining=lambda: 20, control=self.control, min_confidence=0.9)


def test_notifications_require_an_independent_label_and_full_button_review_before_one_tap():
    turn = Turn()
    assert turn.dismiss()
    turn.device.tap.assert_called_once_with(50, 75)
    first, request, _ = turn.model.decide.call_args.args
    current, candidate, review_request, _ = turn.guard.review.call_args.args
    assert first is turn.frames[0] and current is turn.frames[1]
    assert review_request["_reference_screen"] is first
    assert "稍后" not in candidate.model_dump_json()
    assert request == dict(goal="打开播放器", requested_app="播放器", extra_forbidden=["不要打开通知"],
                           _model_binding=DISMISS_REVIEW)
    assert review_request == {**request, "_reference_screen": first}


@pytest.mark.parametrize("label", ["允许", "不允许", "拒绝", "永久跳过", "不再提醒", "同意", "×"])
def test_planner_cannot_select_a_permission_decision_or_unlabelled_close(label):
    turn = Turn()
    turn.model.decide.return_value = plan(label)
    assert not turn.dismiss()
    turn.guard.review.assert_not_called()
    turn.device.tap.assert_not_called()


@pytest.mark.parametrize("change", [
    dict(button_effect="deny"), dict(button_effect="grant"), dict(button_label="暂不"),
    dict(notification_prompt=False), dict(belongs_to_app=False), dict(allow=False),
    dict(target_unchanged=False), dict(risks=["privacy"]), dict(resource="free"),
])
def test_guard_must_agree_on_the_exact_visible_label_effect_ownership_and_authorization(change):
    turn = Turn()
    turn.guard.review.return_value = verdict(**change)
    assert not turn.dismiss()
    turn.device.tap.assert_not_called()


@pytest.mark.parametrize("condition", ["changed", "stale", "other_app", "bad_coordinates", "wrong_action"])
def test_freshness_foreground_and_planner_schema_apply_before_dispatch(condition):
    turn = Turn()
    if condition == "changed":
        turn.frames[-1] = frame("blue")
    elif condition == "stale":
        turn.frames[0] = replace(turn.frames[0], captured_at=turn.frames[0].captured_at - 120)
    elif condition == "other_app":
        turn.device.foreground_package.side_effect = ["example.player", "example.player", "other.app"]
    elif condition == "bad_coordinates":
        turn.model.decide.return_value = plan(move=dict(action="tap", args=dict(x=1001, y=500)))
    else:
        turn.model.decide.return_value = plan(move=dict(action="home", args={}))
    assert not turn.dismiss()
    turn.device.tap.assert_not_called()


def test_cancelling_while_awaiting_a_review_discards_its_approval():
    turn = Turn()
    def cancel(*_):
        turn.control.request_stop()
        return verdict()
    turn.guard.review.side_effect = cancel
    with pytest.raises(ChatHalted):
        turn.dismiss()
    turn.device.tap.assert_not_called()


def test_a_device_error_after_dispatch_propagates_without_resending():
    turn = Turn()
    turn.device.tap.side_effect = DeviceError("missing receipt")
    with pytest.raises(DeviceError):
        turn.dismiss()
    turn.device.tap.assert_called_once_with(50, 75)


def test_compound_launch_with_uncertain_receipt_never_interacts_with_a_notification():
    device, steps = AppDevice(), []
    def start(package):
        device.calls.append(("launch", package))
        device.foreground = package
        raise AppLaunchUnconfirmed()
    device.start_launcher_activity = start
    planner = compound_planner()
    guard = Mock(side_effect=[pre_review(), app_review("permission_required", permission_type="notifications",
                                                       can_dismiss=True)])
    with pytest.raises(ChatHalted, match="通知权限提示"):
        exercise(device, guard, steps, planner=planner, goal=COMPOUND_GOAL)
    assert steps[-1]["status"] == "unverified" and device.calls == [("launch", PACKAGE)]
    planner.decide.assert_called_once()


@pytest.mark.parametrize("after_tap", ["ready", "permission_required"])
def test_compound_app_task_dismisses_notification_once_then_verifies_the_page(after_tap):
    device, steps = AppDevice(), []
    planner = Mock()
    planner.decide.side_effect = [make_decision("launch_app", "等待页面可用。", {"app_name": APP, "verification": "usable_page"}), plan(),
                                  make_decision("finish", "当前是发现页。")]
    notification = app_review("permission_required", permission_type="notifications", can_dismiss=True)
    final = app_review("ready", reason="应用主界面和底部导航可见。") if after_tap == "ready" else notification
    guard = Mock(side_effect=[pre_review(), notification, verdict(), final, guard_verdict(True, "发现页可见。")])

    if after_tap == "ready":
        assert exercise(device, guard, steps, planner=planner, goal=COMPOUND_GOAL)["status"] == "completed"
        assert any(s["action"] == "launch_app" and s["status"] == "verified" and s["evidence"] == "应用主界面和底部导航可见。"
                   for s in steps)
    else:
        with pytest.raises(ChatHalted, match="通知权限提示"):
            exercise(device, guard, steps, planner=planner, goal=COMPOUND_GOAL)
        assert steps[-1]["status"] == "unverified"
    assert device.calls == [("launch", PACKAGE), (50, 75)] and not device.held
    assert planner.decide.call_args_list[1].args[1]["_model_binding"] is DISMISS_REVIEW
    assert [call.args[2]["_model_binding"] for call in guard.call_args_list[1:4]] == [
        APP_REVIEW, DISMISS_REVIEW, APP_REVIEW,
    ]
    assert {s["number"] for s in steps if s["action"] == "launch_app"} == {1}
