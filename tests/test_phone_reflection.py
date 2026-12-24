"""Offline checks of the read-only app launch reflection protocol."""
import json
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from models.base import Reply
from phone_agent.reflection import APP_REVIEW, AppReview, reflect_app_open
from core.settings import Limits


PACKAGE = "example.player"


def reply(state="ready", **fields):
    data = dict(allow=True, screen_safe=True, target_safe=True, risks=[], resource="none",
                reason="独立看到目标应用的界面。", same_page=True, target_unchanged=True,
                background_only_change=False, completion_verified=state == "ready", state=state,
                permission_type="none", can_dismiss=False, requires_verification=False)
    return Reply(json.dumps({**data, **fields}), 2, {})


def observe(reviews, *, packages=None, expected=PACKAGE, device=None, guard=None, **options):
    device = device or SimpleNamespace(
        screenshot=Mock(side_effect=lambda: SimpleNamespace(captured_at=monotonic())),
        foreground_package=Mock(side_effect=packages, return_value=PACKAGE),
    )
    guard = guard or SimpleNamespace(review=Mock(side_effect=reviews))
    context = dict(goal="打开播放器", extra_forbidden=["不要授予通知权限"], _reference_screen="旧图")
    return reflect_app_open(device, guard, app_name="播放器", expected_package=expected, context=context,
                            limits=Limits(settle_seconds=0), remaining=options.pop("remaining", lambda: 20),
                            wait=options.pop("wait", pytest.fail), **options)


def test_loading_reviews_each_fresh_frame_with_its_own_foreground_package():
    guard = SimpleNamespace(review=Mock(side_effect=[reply("loading", reason="显示加载环。"), reply()]))
    waits, loading = [], []
    transition = "example.transition"
    result = observe([], packages=[transition, transition, PACKAGE, PACKAGE], guard=guard,
                     wait=waits.append, on_loading=loading.append)
    assert result.state == "ready" and result.evidence == "独立看到目标应用的界面。"
    assert waits == [0] and loading == ["显示加载环。"]
    first, second = guard.review.call_args_list
    assert first.args[0] is not second.args[0]
    for call, foreground in ((first, transition), (second, PACKAGE)):
        screen, candidate, context, timeout = call.args
        assert candidate.move.action == "finish" and candidate.target_bounds is None
        assert context == dict(goal="打开播放器", requested_app="播放器", extra_forbidden=["不要授予通知权限"],
                               current_foreground_package=foreground, expected_foreground_package=PACKAGE,
                               _model_binding=APP_REVIEW)


def test_loading_budget_ends_without_completion_or_input():
    waits = []
    guard = SimpleNamespace(review=Mock(return_value=reply("loading", reason="仍然是启动徽标。")))
    result = observe([], guard=guard, wait=waits.append)
    assert result.state == "loading" and result.evidence == "仍然是启动徽标。"
    assert len(waits) == 2 and guard.review.call_count == 3


@pytest.mark.parametrize(("before", "after", "expected", "state"), [
    ("other.app", "other.app", PACKAGE, "wrong_app"), (PACKAGE, "other.app", PACKAGE, "wrong_app"),
    (None, PACKAGE, PACKAGE, "unclear"), (PACKAGE, None, PACKAGE, "unclear"), (PACKAGE, PACKAGE, None, "unclear"),
])
def test_ready_requires_an_identified_target_package_before_and_after_review(before, after, expected, state):
    assert observe([reply()], packages=[before, after], expected=expected).state == state


@pytest.mark.parametrize(("state", "before", "after"), [
    ("ready", "example.launcher", "example.launcher"),
    ("ready", "example.transition", PACKAGE), ("ready", None, None), ("wrong_app", PACKAGE, PACKAGE),
    ("unclear", PACKAGE, PACKAGE),
    ("permission_required", PACKAGE, PACKAGE),
])
def test_unknown_icon_cannot_bind_from_a_stale_frame_or_unidentified_screen(state, before, after):
    verdict = reply(state, permission_type="notifications" if state == "permission_required" else "none",
                    can_dismiss=state == "permission_required")
    result = observe([verdict], expected=None, packages=[before, after], icon_source="example.launcher")
    assert result.state != "ready" and result.verified_package is None and not result.can_dismiss


@pytest.mark.parametrize("field", ["allow", "target_safe", "screen_safe", "same_page",
                                   "target_unchanged", "completion_verified"])
def test_ready_requires_current_evidence_and_independent_approval(field):
    assert observe([reply(**{field: False})]).state in {"handoff", "unclear"}


@pytest.mark.parametrize(("state", "permission", "verification", "result_state", "can_dismiss"), [
    ("permission_required", "notifications", False, "permission_required", True),
    ("permission_required", "none", False, "handoff", False),
    ("ready", "notifications", False, "permission_required", False),
    ("ready", "camera", False, "handoff", False),
    ("permission_required", "other", False, "handoff", False),
    ("ready", "none", True, "handoff", False),
    ("handoff", "none", False, "handoff", False),
])
def test_sensitive_permissions_and_verification_force_handoff_without_exposing_credentials(
        state, permission, verification, result_state, can_dismiss):
    result = observe([reply(state, permission_type=permission, requires_verification=verification,
                            reason="private verification code 123456", can_dismiss=True)])
    assert result.state == result_state and result.can_dismiss is can_dismiss
    assert "123456" not in result.evidence


def test_notification_dismissal_is_unavailable_when_the_target_app_is_not_foreground():
    result = observe([reply("permission_required", permission_type="notifications", can_dismiss=True)],
                     packages=["other.app", "other.app"])
    assert result.state == "permission_required" and not result.can_dismiss


@pytest.mark.parametrize(("packages", "fields"), [
    ([None, None], {}), (["other.launcher", PACKAGE], {}), ([PACKAGE, PACKAGE], {}),
    (["other.launcher"] * 2, {"same_page": False}),
    (["other.launcher"] * 2, {"completion_verified": True}),
])
def test_desktop_report_requires_consistent_foreground_and_visual_evidence(packages, fields):
    assert observe([reply("home", **fields)], packages=packages).state == "unclear"


def test_contradictory_ready_and_permission_results_cannot_trigger_a_dismissal():
    result = observe([reply("permission_required", permission_type="notifications", can_dismiss=True,
                            completion_verified=True)])
    assert result.state == "permission_required" and not result.can_dismiss


def test_denied_notification_review_keeps_the_blocker_without_authorizing_a_tap():
    result = observe([reply("permission_required", permission_type="notifications", can_dismiss=True,
                            allow=False, reason="private notification contents")])
    assert result.state == "permission_required" and result.permission_type == "notifications"
    assert not result.can_dismiss and "通知" in result.evidence and "private" not in result.evidence


def test_verification_handoff_keeps_the_reason_even_when_the_guard_rejects_operation():
    result = observe([reply("handoff", requires_verification=True, allow=False, reason="验证码 123456")])
    assert result.state == "handoff" and "验证码" in result.evidence and "123456" not in result.evidence


def test_read_only_review_cannot_report_expired_evidence():
    screen = SimpleNamespace(captured_at=monotonic())
    device = SimpleNamespace(screenshot=lambda: screen, foreground_package=lambda: PACKAGE)

    def slow_review(*_):
        screen.captured_at -= 120
        return reply()

    result = observe([], device=device, guard=SimpleNamespace(review=slow_review))
    assert result.state == "unclear" and "有效时间" in result.evidence


def test_cancellation_in_loading_wait_prevents_the_next_model_call():
    guard = SimpleNamespace(review=Mock(return_value=reply("loading")))
    with pytest.raises(InterruptedError):
        observe([], guard=guard, wait=Mock(side_effect=InterruptedError))
    guard.review.assert_called_once()


def test_unrecognized_model_states_do_not_open_the_protocol_to_actions():
    with pytest.raises(ValidationError):
        AppReview.model_validate_json(reply("tap", x=5).raw)
