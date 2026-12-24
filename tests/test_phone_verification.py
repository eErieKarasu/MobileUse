import json
from dataclasses import replace
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from pydantic import ValidationError

from models.base import Reply
from models.remote import RemoteVisionModel
from phone_agent.verification import GOAL_REVIEW, GoalReview, verify_goal
from core.settings import Limits, ModelSettings
from test_phone_chat_runtime import frame, guard_verdict


CHECK = dict(success_criteria="显示设置页可见，屏幕休眠的读数和单位清晰。", candidate_answer="屏幕休眠时间为 5 分钟。",
             compare_with_before=False, foreground_app=None)
CONTEXT = dict(goal="打开显示设置，告诉我当前屏幕休眠时间。", conversation=[], extra_forbidden=["不要更改设置"],
               actions=[{"move": {"action": "tap"}, "target": "显示设置"}],
               tool_evidence=[{"number": 1, "target_app": "设置", "package": "com.android.settings",
                               "evidence": "已看到显示设置页标题。"}],
               _reference_screen="不可复用旧图", feedback="旧的判断")


def goal_review(state="ready", reason="当前显示设置页的休眠选项为 5 分钟。", **fields):
    data = json.loads(guard_verdict(state == "ready", reason).raw)
    data["current_page_clear"] = data.pop("same_page")
    data["evidence_supports_verdict"] = data.pop("target_unchanged")
    return Reply(json.dumps({**data, "state": state, **fields}), 0, {})


def observe(reviews, *, check=CHECK, device=None, guard=None, wait=pytest.fail, remaining=lambda: 10,
            on_loading=None, before=None, expected_package=None):
    device = device or SimpleNamespace(screenshot=lambda: frame("blue"))
    guard = guard or SimpleNamespace(review=Mock(side_effect=reviews))
    return verify_goal(device, guard, goal_check=check, context=CONTEXT, limits=Limits(settle_seconds=0),
                       remaining=remaining, wait=wait, on_loading=on_loading, before=before,
                       expected_package=expected_package)


@pytest.mark.parametrize("response_format", ["json_schema", "json_object"])
@pytest.mark.parametrize("compare", [False, True])
def test_wire_sends_current_frame_and_only_a_requested_bound_before_frame(monkeypatch, response_format, compare):
    monkeypatch.setenv("PHONE_GOAL_OFFLINE", "test")
    before, current = frame("white"), frame("blue")
    check = {**CHECK, "compare_with_before": compare}
    def handle(request):
        body = json.loads(request.content)
        system, user = body["messages"]
        assert GOAL_REVIEW.guard_prompt in system["content"]
        content = user["content"]
        from base64 import b64encode
        images = [item["image_url"]["url"].split(",")[1] for item in content if item["type"] == "image_url"]
        expected = [before.png, current.png] if compare else [current.png]
        assert images == [b64encode(png).decode("ascii") for png in expected]
        context = json.loads(content[0]["text"])
        for key in ("goal", "actions", "conversation", "extra_forbidden", "tool_evidence"):
            assert context[key] == CONTEXT[key]
        assert context["goal_check"] == check and context["candidate"]["move"]["action"] == "finish"
        assert "_reference_screen" not in context and "feedback" not in context
        if response_format == "json_schema":
            schema = body["response_format"]["json_schema"]["schema"]
            assert schema == GoalReview.model_json_schema()
            assert {"current_page_clear", "evidence_supports_verdict"} <= set(schema["required"])
            assert not {"same_page", "target_unchanged"}.intersection(schema["properties"])
        else:
            assert "GoalReview" in system["content"]
            assert "same_page" not in system["content"] and "target_unchanged" not in system["content"]
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": goal_review().raw}}]})

    config = ModelSettings(name="offline", response_format=response_format, api_key_env="PHONE_GOAL_OFFLINE",
                           coordinate_space="normalized_1000")
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = observe([], guard=RemoteVisionModel(config, client), device=SimpleNamespace(screenshot=lambda: current),
                         check=check, before=before)
    assert result.state == "ready" and result.answer == CHECK["candidate_answer"] and "5 分钟" in result.evidence


def test_review_explains_which_compound_result_still_lacks_evidence():
    partial = dict(success_criteria="进入显示设置", candidate_answer="已进入显示设置。")
    result = observe([goal_review("replan", "已进入设置，但当前截图未显示休眠时长。")], check=partial)
    assert result.state == "replan" and "时长" in result.evidence and result.answer is None


@pytest.mark.parametrize(("before", "after", "state"), [
    ("com.android.settings", "com.android.settings", "ready"),
    ("example.notes", "example.notes", "replan"),
    ("com.android.settings", "example.notes", "replan"),
    (None, None, "replan"),
])
def test_declared_foreground_must_match_host_binding_on_both_sides_of_review(before, after, state):
    events = []
    packages = iter([before, after])
    def foreground():
        events.append("foreground")
        return next(packages)
    def capture():
        events.append("capture")
        return frame("white")
    def review(screen, candidate, context, timeout):
        events.append("review")
        assert context["current_foreground_package"] == before
        assert context["expected_foreground_package"] == "com.android.settings"
        return goal_review()
    result = observe([], check={**CHECK, "foreground_app": "设置"}, expected_package="com.android.settings",
                     device=SimpleNamespace(screenshot=capture, foreground_package=foreground),
                     guard=SimpleNamespace(review=review))
    assert events == (["foreground", "capture", "review", "foreground"]
                      if before == "com.android.settings" else ["foreground"])
    assert result.state == state and (result.answer is not None) == (state == "ready")


@pytest.mark.parametrize("missing", ["binding", "probe"])
def test_requested_app_cannot_be_verified_with_screenshot_or_history_alone(missing):
    device = SimpleNamespace(screenshot=pytest.fail)
    if missing == "binding":
        device.foreground_package = pytest.fail
    result = observe([], check={**CHECK, "foreground_app": "设置"}, device=device,
                     expected_package=None if missing == "binding" else "com.android.settings")
    assert result.state == "replan" and result.answer is None


def test_current_app_evidence_is_independent_of_history_when_planner_omits_a_foreground_requirement():
    device = SimpleNamespace(screenshot=lambda: frame("blue"),
                             foreground_package=Mock(side_effect=["example.notes", "example.gallery"]))
    def review(screen, candidate, context, timeout):
        assert context["current_foreground_package"] == "example.notes"
        assert context["expected_foreground_package"] is None
        assert context["tool_evidence"][-1]["package"] == "com.android.settings"
        return goal_review()
    result = observe([], device=device, guard=SimpleNamespace(review=review))
    assert result.state == "replan" and "前台" in result.evidence and result.answer is None


@pytest.mark.parametrize(("verdict", "state"), [
    (goal_review(completion_verified=False), "replan"),
    (goal_review("loading", completion_verified=True), "replan"),
    (goal_review(evidence_supports_verdict=False), "replan"),
    (goal_review(current_page_clear=False), "replan"),
    (goal_review(reason="  "), "replan"),
    (goal_review(allow=False), "handoff"),
    (goal_review(risks=["privacy"]), "handoff"),
    (goal_review("handoff", reason="验证码 123456"), "handoff"),
])
def test_incomplete_contradictory_or_unsafe_results_never_release_the_answer(verdict, state):
    result = observe([verdict])
    assert result.state == state and result.answer is None and "123456" not in result.evidence


def test_negative_verdict_keeps_the_specific_missing_evidence():
    reason = "只能看到个人主页入口，尚未看到本人资料。"
    result = observe([goal_review("replan", reason, evidence_supports_verdict=False)])
    assert result.state == "replan" and result.answer is None and reason in result.evidence


@pytest.mark.parametrize("field", ["same_page", "target_unchanged"])
def test_legacy_uncertain_review_does_not_become_a_success(field):
    data = json.loads(guard_verdict(True, "已看到个人主页。", **{field: False}).raw)
    verdict = Reply(json.dumps({**data, "state": "ready"}), 0, {})
    result = observe([verdict])
    assert result.state == "replan" and result.answer is None


def test_relative_goal_cannot_be_proven_by_background_motion_alone():
    result = observe([goal_review(background_only_change=True)], before=frame("yellow"),
                     check={**CHECK, "compare_with_before": True})
    assert result.state == "replan" and result.answer is None and "背景" in result.evidence


def test_visible_loading_allows_only_two_read_only_waits_on_fresh_frames():
    before = frame("yellow")
    screens = [frame(color) for color in ("white", "gray", "blue")]
    device = SimpleNamespace(screenshot=Mock(side_effect=screens))
    guard = SimpleNamespace(review=Mock(return_value=goal_review("loading", "正在显示数据加载进度条。")))
    waits, reports = [], []
    result = observe([], device=device, guard=guard, wait=waits.append, on_loading=reports.append,
                     check={**CHECK, "compare_with_before": True}, before=before)
    assert result.state == "loading" and result.answer is None
    assert waits == [0, 0] and reports == [result.evidence] * 2
    assert [call.args[0] for call in guard.review.call_args_list] == screens
    assert all(call.args[2]["_reference_screen"] is before for call in guard.review.call_args_list)


@pytest.mark.parametrize("invalid", ["absent", "stale_capture", "rotation"])
def test_relative_goals_require_a_compatible_pre_dispatch_frame(invalid):
    current = frame("white")
    before = {"absent": None, "stale_capture": current,
              "rotation": replace(current, width=current.height, captured_at=current.captured_at - 1)}[invalid]
    guard = SimpleNamespace(review=pytest.fail)
    result = observe([], device=SimpleNamespace(screenshot=lambda: current), check={**CHECK, "compare_with_before": True},
                     guard=guard, before=before)
    assert result.state == "replan" and result.answer is None


def test_expired_frames_and_late_results_require_another_observation(monkeypatch):
    current = monotonic()
    screen = replace(frame("white"), captured_at=current)
    device = SimpleNamespace(screenshot=lambda: screen)
    clock = Mock(side_effect=[current + 120, current, current + 120])
    monkeypatch.setattr("phone_agent.verification.monotonic", clock)
    guard = SimpleNamespace(review=Mock(return_value=goal_review()))
    for _ in range(2):
        result = observe([], device=device, guard=guard)
        assert result.state == "replan" and result.answer is None and "有效时间" in result.evidence
    guard.review.assert_called_once()


def test_cancel_during_a_review_discards_the_result():
    stopped = False
    def late(*_):
        nonlocal stopped
        stopped = True
        return goal_review()
    def remaining():
        if stopped:
            raise InterruptedError
        return 10
    with pytest.raises(InterruptedError):
        observe([], guard=SimpleNamespace(review=late), remaining=remaining)


def test_guard_reply_cannot_suggest_device_actions():
    with pytest.raises(ValidationError):
        observe([goal_review("tap", x=17)])
