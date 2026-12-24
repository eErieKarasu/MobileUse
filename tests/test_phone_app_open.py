"""Exercise app opening through the same run_tasks entry point as the dashboard."""
import json
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image, ImageDraw

from mobile.adb import ADB, DeviceError, DeviceInfo, DeviceOffline, DeviceUnauthorized
from mobile.apps import AmbiguousApp, AppLaunchRejected, AppLaunchUnconfirmed
from perception.screenshot import Screenshot
from phone_agent.loop import ChatControl, ChatHalted, PhoneChat
from phone_agent.reflection import APP_REVIEW
from runtime.policy import SafetyViolation
from core.settings import Limits, SafetySettings, Settings
from tasks.runner import run_tasks
from test_phone_chat_runtime import Device, frame, guard_verdict, make_decision
from test_phone_reflection import reply as app_review


APP = "小红书"
PACKAGE = "example.notebook"
LAUNCHER = "example.launcher"
GOAL = "帮我打开小红书。"
COMPOUND_GOAL = "打开小红书并告诉我当前页面"


class AppDevice(Device):
    def __init__(self, *, resolved=PACKAGE, initial=LAUNCHER, opened=PACKAGE):
        super().__init__()
        self.resolved = resolved
        self.foreground = initial
        self.opened = opened
        self.resolutions = []

    def resolve_launchable_app(self, name):
        self.resolutions.append(name)
        return self.resolved if name == APP else None

    def foreground_package(self):
        return self.foreground

    def launch_app(self, package):
        assert self.held and package == self.resolved
        self.calls.append(("launch", package))
        self.foreground = self.opened
        self.screen = frame("blue")

    def tap(self, x, y):
        super().tap(x, y)
        self.foreground = self.opened


def exercise(device, guard, steps, *, goal=GOAL, planner=None, control=None, forbidden=()):
    settings = Settings(limits=Limits(max_steps=4, settle_seconds=0),
                        safety=SafetySettings(extra_forbidden=list(forbidden)))
    chat = PhoneChat(goal, [], control or ChatControl(), pytest.fail, on_step=steps.append)
    result, = run_tasks(device, planner, SimpleNamespace(review=guard), settings, phone_chat=chat)
    return result


def pre_review():
    return guard_verdict(False, "桌面可见，允许启动用户指定的应用。")


def system_open(device, steps, **options):
    def unexpected_vision(*args):
        pytest.fail("Standalone app opening must not capture a screen or call a visual model")
    device.screenshot = unexpected_vision
    return exercise(device, unexpected_vision, steps, planner=SimpleNamespace(decide=unexpected_vision), **options)


def compound_planner(name=APP):
    planner = Mock()
    planner.decide.side_effect = [make_decision("launch_app", "等到应用界面可用。", {"app_name": name, "verification": "usable_page"}),
                                  make_decision("finish", "当前页面可用。")]
    return planner


def test_configured_service_only_uses_the_native_launcher_for_a_resolved_open_request(tmp_path, monkeypatch):
    from phone_agent import service

    name, package = "星图", "example.star.chart"
    config = tmp_path / "config.yaml"
    config.write_text("limits:\n  settle_seconds: 0\n")
    device = AppDevice(resolved=package, opened=package)
    device.resolve_launchable_app = Mock(return_value=package)
    device.screenshot = Mock(side_effect=AssertionError("System task requested a screenshot"))
    device.start_launcher_activity = device.launch_app
    device.launch_app = Mock(side_effect=AssertionError("Use the native launcher"))
    model = Mock(side_effect=AssertionError("System task created a visual model"))
    monkeypatch.setattr(service, "RemoteVisionModel", model)
    monkeypatch.setattr(service, "ADB", lambda *_: SimpleNamespace(connect=lambda: "fake-serial"))
    monkeypatch.setattr(service, "MobileRuntime", lambda _: device)

    steps = []
    result = service.run_configured_chat(config, f"打开{name}", [], ChatControl(), pytest.fail, on_step=steps.append)
    assert result["status"] == "completed" and steps[-1]["status"] == "verified"
    assert device.calls == [("launch", package)] and {step["number"] for step in steps} == {1}
    device.resolve_launchable_app.assert_called_once_with(name)
    device.screenshot.assert_not_called()
    model.assert_not_called()


def app_icon():
    icon = make_decision("tap", "点击桌面上的小红书图标。", {"x": 500, "y": 500}, opens_app=APP)
    return replace(icon, raw=json.dumps({**json.loads(icon.raw), "target": "小红书图标"}))


@pytest.mark.parametrize(("name", "package"), [("微信读书", "com.tencent.weread"), ("星图", "example.star.chart")])
def test_standalone_open_already_in_target_package_needs_no_input_or_visual_review(name, package):
    device, steps = AppDevice(initial=package), []
    device.resolve_launchable_app = Mock(return_value=package)
    result = system_open(device, steps, goal=f"打开{name}")
    assert result["status"] == "completed" and name in result["reason"]
    assert steps[-1]["status"] == "verified" and not device.calls
    assert "前台" in steps[-1]["evidence"] and "页面可用" not in steps[-1]["expected"]
    device.resolve_launchable_app.assert_called_once_with(name)


@pytest.mark.parametrize("suffix", ["应用", " App"])
def test_generic_app_suffix_still_resolves_the_full_installed_label_first(suffix):
    device, steps = AppDevice(), []
    assert system_open(device, steps, goal=f"打开{APP}{suffix}")["status"] == "completed"
    assert device.resolutions == [APP + suffix, APP] and device.calls == [("launch", PACKAGE)]


def test_compact_search_syntax_can_still_open_an_exact_installed_app_name():
    device, steps = AppDevice(), []
    name = "星图搜索助手"
    device.resolve_launchable_app = Mock(side_effect={name: PACKAGE, "星图": "example.star"}.get)
    assert system_open(device, steps, goal="打开" + name)["status"] == "completed"
    device.resolve_launchable_app.assert_called_once_with(name)
    assert steps[-1]["action"] == "launch_app" and device.calls == [("launch", PACKAGE)]


def test_one_native_launch_waits_for_the_target_package_without_visual_review():
    package = "com.tencent.weread"
    device, steps = AppDevice(resolved=package, opened=package), []
    device.resolve_launchable_app = Mock(return_value=package)
    after_launch = []
    def foreground():
        if not device.calls:
            return "com.tencent.mm"
        after_launch.append(package if after_launch else "example.transition")
        return after_launch[-1]
    device.foreground_package = foreground
    result = system_open(device, steps, goal="打开微信读书")
    assert result["status"] == "completed" and after_launch[:2] == ["example.transition", package]
    device.resolve_launchable_app.assert_called_once_with("微信读书")
    assert device.calls == [("launch", package)] and not device.held
    assert {s["number"] for s in steps} == {1}
    assert steps[-1]["action"] == "launch_app" and steps[-1]["status"] == "verified"


def test_missing_then_transitional_foreground_can_settle_without_visual_review():
    device, steps = AppDevice(), []
    device.read_ui_tree = Mock(return_value=None)
    after_dispatch = iter([None, "android.transition", PACKAGE])
    device.foreground_package = lambda: next(after_dispatch) if device.calls else LAUNCHER
    assert system_open(device, steps)["status"] == "completed"
    assert device.calls == [("launch", PACKAGE)]
    device.read_ui_tree.assert_called_once_with()


@pytest.mark.parametrize("new_foreground", [PACKAGE, "other.app"])
def test_standalone_open_rechecks_the_foreground_after_preparing_the_launcher(new_foreground):
    device, steps = AppDevice(), []
    send = Mock()
    def prepare(package):
        device.foreground = new_foreground
        return send
    device.prepare_launcher_activity = prepare
    if new_foreground == PACKAGE:
        assert system_open(device, steps)["status"] == "completed" and steps[-1]["status"] == "verified"
    else:
        with pytest.raises(ChatHalted):
            system_open(device, steps)
        assert not any(s["status"] == "verified" for s in steps)
    send.assert_not_called()
    assert not device.calls


@pytest.mark.parametrize("approved", [True, False])
def test_compound_reader_request_checks_the_restored_page_without_interacting(approved):
    name, package = "微信读书", "example.reader"
    goal = f"打开{name}并告诉我当前页面"
    device, steps = AppDevice(initial=package), []
    device.resolve_launchable_app = lambda label: package if label == name else None
    image = Image.new("RGB", (180, 240), "white")
    draw = ImageDraw.Draw(image)
    draw.text((8, 12), "Chapter 3", fill="black")
    draw.text((8, 46), "Sample book text.", fill="black")
    draw.text((8, 210), "42%      Membership", fill="black")
    data = BytesIO()
    image.save(data, format="PNG")
    device.screen = Screenshot.from_png(data.getvalue())
    planner = compound_planner(name)
    evidence = "阅读页可见章节和进度，会员入口未遮挡正文。"
    guard = Mock(side_effect=[app_review("ready", reason=evidence), guard_verdict(True, evidence)] if approved
                 else [app_review("unclear", allow=False, reason="private model reply: 123456")])
    if approved:
        result = exercise(device, guard, steps, goal=goal, planner=planner)
        assert result["status"] == "completed"
        assert any(step["action"] == "launch_app" and step["status"] == "verified" and step["evidence"] == evidence
                   for step in steps)
    else:
        with pytest.raises(ChatHalted) as stopped:
            exercise(device, guard, steps, goal=goal, planner=planner)
        assert steps[-1]["status"] == "unverified" and steps[-1]["evidence"] == str(stopped.value)
        assert "接管" not in str(stopped.value) and "123456" not in repr(steps)
    screen, candidate, context, _ = guard.call_args_list[0].args
    assert context["_model_binding"] is APP_REVIEW and screen.fingerprint == device.screen.fingerprint
    assert context["expected_foreground_package"] == context["current_foreground_package"] == package
    assert candidate.move.action == "finish" and candidate.target == name
    assert "可用界面" in candidate.completion_evidence
    assert not device.calls


def test_loading_rechecks_the_app_in_place_without_relaunch():
    device, steps = AppDevice(), []
    guard = Mock(side_effect=[pre_review(), app_review("loading", reason="当前是启动图。"), app_review("ready"),
                              guard_verdict(True, "当前页面可见。")])
    assert exercise(device, guard, steps, goal=COMPOUND_GOAL, planner=compound_planner())["status"] == "completed"
    assert device.calls == [("launch", PACKAGE)] and guard.call_count == 3
    assert sum(call.args[2]["_model_binding"] is APP_REVIEW for call in guard.call_args_list) == 2
    assert {s["number"] for s in steps if s["action"] == "launch_app"} == {1} and steps[-1]["status"] == "verified"


@pytest.mark.parametrize(("foreground", "verdict"), [
    ("example.other", app_review("ready")),
    (PACKAGE, app_review("handoff", requires_verification=True, reason="需要输入验证码 123456")),
])
def test_wrong_foreground_or_verification_challenge_cannot_complete(foreground, verdict):
    device, steps = AppDevice(opened=foreground), []
    guard = Mock(side_effect=[pre_review(), verdict])
    with pytest.raises(ChatHalted) as stopped:
        exercise(device, guard, steps, goal=COMPOUND_GOAL, planner=compound_planner())
    assert device.calls == [("launch", PACKAGE)]
    assert not any(s["status"] == "verified" for s in steps)
    assert "123456" not in str(stopped.value) and "123456" not in repr(steps)


def test_device_error_during_launch_never_dispatches_a_second_input():
    device, steps = AppDevice(), []
    device.launch_app = Mock(side_effect=DeviceError("offline input error"))
    with pytest.raises(DeviceError):
        system_open(device, steps)
    device.launch_app.assert_called_once_with(PACKAGE)
    assert not device.held and steps[-1]["status"] == "failed"


@pytest.mark.parametrize("rejection_stage", ["prepare", "dispatch"])
def test_android_launch_rejection_reaches_dashboard_with_its_public_reason(tmp_path, monkeypatch, rejection_stage):
    from phone_agent import service

    config = tmp_path / "config.yaml"
    config.write_text("model:\n  name: offline\n")
    device, steps = AppDevice(), []
    device.start_launcher_activity = Mock(side_effect=AppLaunchRejected("private-shell-output"))
    if rejection_stage == "prepare":
        device.prepare_launcher_activity = Mock(side_effect=AppLaunchRejected("private-shell-output"))
    model = Mock()
    model.review.return_value = pre_review()
    monkeypatch.setattr(service, "RemoteVisionModel", lambda _: model)
    monkeypatch.setattr(service, "ADB", lambda *_: SimpleNamespace(connect=lambda: "fake-serial"))
    monkeypatch.setattr(service, "MobileRuntime", lambda _: device)

    result = service.run_configured_chat(config, GOAL, [], ChatControl(), pytest.fail, on_step=steps.append)
    assert result == {"status": "failed", "reason": f"Android 拒绝启动「{APP}」。"}
    assert steps[-1]["status"] == "failed" and steps[-1]["evidence"] == result["reason"]
    assert "private-shell-output" not in repr(steps) and not device.calls
    if rejection_stage == "prepare":
        device.prepare_launcher_activity.assert_called_once_with(PACKAGE)
        device.start_launcher_activity.assert_not_called()
        assert not any(step["status"] == "executing" for step in steps)
    else:
        device.start_launcher_activity.assert_called_once_with(PACKAGE)
    model.review.assert_not_called()


@pytest.mark.parametrize(("state", "advice"), [("offline", "重新连接"), ("unauthorized", "确认调试授权")])
def test_app_request_without_a_ready_device_names_app_and_connection_state(tmp_path, monkeypatch, state, advice):
    from phone_agent import service

    config = tmp_path / "config.yaml"
    config.write_text("model:\n  name: offline\n")
    adb = ADB(serial="phone")
    monkeypatch.setattr(adb, "devices", lambda: [DeviceInfo("phone", state)])
    monkeypatch.setattr(service, "ADB", lambda *_: adb)
    monkeypatch.setattr(service, "RemoteVisionModel", lambda _: Mock())
    result = service.run_configured_chat(config, "打开设置", [], ChatControl(), pytest.fail)
    assert result["status"] == "failed"
    assert advice in result["reason"] and "尚未发送打开「设置」的请求" in result["reason"]


@pytest.mark.parametrize("during_lookup", ["unchanged", "changed_foreground", "stopped", "read_error"])
def test_visual_launch_rechecks_freshness_and_cancellation_after_prepare(during_lookup):
    device, steps, control = AppDevice(), [], ChatControl()
    send = Mock(side_effect=lambda: device.launch_app(PACKAGE))
    control.dispatch = Mock(wraps=control.dispatch)

    def prepare(package):
        assert package == PACKAGE and steps[-1]["status"] == "reviewing"
        if during_lookup == "changed_foreground":
            device.foreground = "example.other"
        elif during_lookup == "stopped":
            control.request_stop()
        elif during_lookup == "read_error":
            raise DeviceError("private-query-output")
        return send

    device.prepare_launcher_activity = prepare
    guard = Mock(side_effect=[pre_review(), app_review(), guard_verdict(True, "页面可见。")])
    if during_lookup == "unchanged":
        assert exercise(device, guard, steps, control=control, goal=COMPOUND_GOAL,
                        planner=compound_planner())["status"] == "completed"
        control.dispatch.assert_called_once_with(send)
        send.assert_called_once_with()
        assert device.calls == [("launch", PACKAGE)]
    else:
        with pytest.raises(DeviceError if during_lookup == "read_error" else ChatHalted):
            exercise(device, guard, steps, control=control, goal=COMPOUND_GOAL, planner=compound_planner())
        if during_lookup == "read_error":
            assert steps[-1]["status"] == "failed" and "未发送启动请求" in steps[-1]["evidence"]
        control.dispatch.assert_not_called()
        send.assert_not_called()
        assert not device.calls and "private-query-output" not in repr(steps)


@pytest.mark.parametrize("foreground", [PACKAGE, LAUNCHER])
def test_uncertain_launch_receipt_only_observes_the_foreground_package(foreground):
    device, steps = AppDevice(), []

    def launch(package):
        device.calls.append(("launch", package))
        device.foreground = foreground
        raise AppLaunchUnconfirmed("private-shell-output")

    device.start_launcher_activity = launch
    if foreground == PACKAGE:
        assert system_open(device, steps)["status"] == "completed"
        assert steps[-1]["status"] == "verified" and "effect" not in steps[-1]
    else:
        with pytest.raises(ChatHalted) as stopped:
            system_open(device, steps)
        assert APP in str(stopped.value)
        assert steps[-1]["status"] == "unverified" and steps[-1]["evidence"] == str(stopped.value)
    assert device.calls == [("launch", PACKAGE)]
    assert "private-shell-output" not in repr(steps)
    assert not any(step["status"] == "executed" for step in steps)


@pytest.mark.parametrize("foreground", [LAUNCHER, PACKAGE + ".other"])
def test_nonmatching_foreground_never_confirms_a_standalone_launch(foreground):
    device, steps = AppDevice(opened=foreground), []
    with pytest.raises(ChatHalted) as stopped:
        system_open(device, steps)
    assert str(stopped.value) == steps[-1]["evidence"] and APP in str(stopped.value)
    assert steps[-1]["status"] == "unverified"
    assert device.calls == [("launch", PACKAGE)]


@pytest.mark.parametrize(("error", "detail"), [
    (DeviceOffline(), "请重新连接"),
    (DeviceUnauthorized(), "调试授权"),
])
def test_failed_post_launch_read_reports_only_the_established_cause(error, detail):
    device, steps = AppDevice(), []
    foreground = device.foreground_package
    def read():
        if device.calls:
            raise error
        return foreground()
    device.foreground_package = read
    with pytest.raises(ChatHalted) as stopped:
        system_open(device, steps)
    reason = str(stopped.value)
    assert reason == steps[-1]["evidence"] and APP in reason and detail in reason
    assert all(text not in reason for text in ("private diagnostic", "停在桌面"))


@pytest.mark.parametrize("package", [PACKAGE, LAUNCHER])
def test_ambiguous_system_foreground_uses_only_the_visible_tree_package(package):
    device, steps = AppDevice(opened=None), []
    device.read_ui_tree = Mock(return_value=SimpleNamespace(sole_package=package))
    if package == PACKAGE:
        assert system_open(device, steps)["status"] == "completed"
    else:
        with pytest.raises(ChatHalted):
            system_open(device, steps)
    assert device.read_ui_tree.call_count == (1 if package == PACKAGE else 2)
    assert device.calls == [("launch", PACKAGE)]


@pytest.mark.parametrize("state,uncertain_receipt", [("ready", False), ("permission_required", True), ("unclear", False)])
def test_missing_foreground_and_tree_use_visual_identity_without_another_input(state, uncertain_receipt):
    device, steps = AppDevice(opened=None), []
    device.read_ui_tree = Mock(return_value=None)
    if uncertain_receipt:
        def send(package):
            device.launch_app(package)
            raise AppLaunchUnconfirmed()
        device.start_launcher_activity = send
    guard = Mock(return_value=app_review(state, **({"can_dismiss": True, "permission_type": "notifications"}
                                                   if state == "permission_required" else {})))
    if state == "ready":
        assert exercise(device, guard, steps)["status"] == "completed"
    else:
        with pytest.raises(ChatHalted):
            exercise(device, guard, steps)
    guard.assert_called_once()
    assert guard.call_args.args[2]["require_visible_identity"]
    assert device.calls == [("launch", PACKAGE)]


def test_visual_identity_cannot_overrule_new_system_evidence():
    device, steps = AppDevice(opened=None), []
    def review(*args):
        device.foreground = "other.app"
        return app_review("ready")
    with pytest.raises(ChatHalted):
        exercise(device, review, steps)
    assert steps[-1]["status"] == "unverified"
    assert device.calls == [("launch", PACKAGE)]


@pytest.mark.parametrize("cancel_after_dispatch", [False, True])
def test_cancellation_fences_launch_and_discards_late_verification(cancel_after_dispatch):
    device, control, steps = AppDevice(), ChatControl(), []
    def prepare(package):
        if not cancel_after_dispatch:
            control.request_stop()
        return lambda: device.launch_app(package)
    def foreground():
        if device.calls:
            control.request_stop()
        return device.foreground
    device.prepare_launcher_activity = prepare
    device.foreground_package = foreground

    with pytest.raises(ChatHalted, match="已停止"):
        system_open(device, steps, control=control)
    assert device.calls == ([("launch", PACKAGE)] if cancel_after_dispatch else []) and not device.held
    assert not any(s["status"] == "verified" for s in steps)


@pytest.mark.parametrize("already_foreground", [True, False])
def test_standalone_open_with_a_visual_constraint_uses_no_screen_or_input(already_foreground):
    device, steps = AppDevice(initial=PACKAGE if already_foreground else LAUNCHER), []
    forbidden = ["请勿离开当前草稿"]
    if already_foreground:
        assert system_open(device, steps, forbidden=forbidden)["status"] == "completed"
    else:
        with pytest.raises((ChatHalted, SafetyViolation)):
            system_open(device, steps, forbidden=forbidden)
        assert not any(s["status"] == "verified" for s in steps)
    assert not device.calls


@pytest.mark.parametrize("ambiguous", [False, True])
def test_unresolved_or_ambiguous_standalone_app_does_not_guess_a_target(ambiguous):
    device, steps = AppDevice(resolved=None, initial=PACKAGE), []
    if ambiguous:
        device.resolve_launchable_app = Mock(side_effect=AmbiguousApp("private catalog output"))
    planner = Mock(supports_text_planning=True)
    planner.decide.return_value = SimpleNamespace(raw=json.dumps({"step": {
        "move": {"action": "launch_app", "args": {"app_name": APP, "verification": "foreground"}},
        "confidence": 1, "risks": [], "on_success": "finish"}}))
    device.screenshot = Mock(side_effect=AssertionError("No visual guess"))
    with pytest.raises(ChatHalted) as stopped:
        exercise(device, pytest.fail, steps, planner=planner)
    assert planner.decide.call_count == int(not ambiguous)
    if not ambiguous:
        assert device.resolutions == [APP]
    assert APP in str(stopped.value) and "private catalog output" not in str(stopped.value)
    if ambiguous:
        assert "包名" in str(stopped.value)
    assert not any(s["status"] == "verified" for s in steps) and not device.calls


def test_standalone_open_without_a_launcher_cannot_use_a_visual_fallback():
    device, steps = AppDevice(), []
    device.can_launch_app = lambda: False
    with pytest.raises(ChatHalted) as stopped:
        system_open(device, steps)
    assert APP in str(stopped.value) and not device.calls
    assert not any(s["status"] == "verified" for s in steps)


def test_compound_launch_reviews_the_visual_constraint_before_dispatch():
    device, steps = AppDevice(), []
    forbidden = "请勿离开当前草稿"

    def review(screen, candidate, context, timeout):
        assert context["extra_forbidden"] == [forbidden] and candidate.move.action == "launch_app"
        return guard_verdict(False, "当前草稿未保存。", allow=False)

    with pytest.raises(SafetyViolation):
        exercise(device, review, steps, forbidden=[forbidden], goal=COMPOUND_GOAL, planner=compound_planner())
    assert not device.calls and steps[-1]["status"] == "blocked"


def test_compound_request_continues_planning_after_successful_launch():
    device, steps = AppDevice(), []
    goal = "打开小红书并告诉我当前页面"
    planner = Mock()
    planner.decide.side_effect = [make_decision("launch_app", "先打开应用。", {"app_name": APP}),
                                  make_decision("finish", "当前是发现页。")]
    guard = Mock(side_effect=[pre_review(), guard_verdict(True, "发现页可见。")])
    result = exercise(device, guard, steps, goal=goal, planner=planner)
    assert result == {"status": "completed", "reason": "当前是发现页。"}
    assert planner.decide.call_count == 2 and device.calls == [("launch", PACKAGE)]
    guard.assert_called_once()
    assert [(s["number"], s["action"]) for s in steps if s["status"] == "verified"] == [
        (1, "launch_app"), (2, "finish")]


@pytest.mark.parametrize("changed_package", [True, False])
def test_unresolved_compound_target_uses_reviewed_icon_and_requires_foreground_change(changed_package):
    device, steps = AppDevice(resolved=None, opened=PACKAGE if changed_package else LAUNCHER), []
    planner = Mock()
    planner.decide.side_effect = [app_icon(), make_decision("finish", "当前是发现页。")]
    guard = Mock(side_effect=[pre_review(), app_review(), guard_verdict(True, "发现页可见。")])
    if changed_package:
        assert exercise(device, guard, steps, planner=planner, goal=COMPOUND_GOAL)["status"] == "completed"
        assert guard.call_args_list[1].args[2]["_model_binding"] is APP_REVIEW
        assert any(s["status"] == "verified" and s["action"] == "tap" and s["effect"] == "matched" for s in steps)
    else:
        with pytest.raises(ChatHalted):
            exercise(device, guard, steps, planner=planner, goal=COMPOUND_GOAL)
        assert not any(s["status"] == "verified" for s in steps)
    assert device.calls == [(50, 75)]
    assert guard.call_args_list[0].args[1].move.action == "tap"


def test_visual_fallback_never_taps_an_icon_that_moved_after_review():
    device, steps = AppDevice(resolved=None), []
    planner = Mock()
    planner.decide.side_effect = [app_icon(), make_decision("stop", "未找到原来的图标。")]

    def review(screen, candidate, context, timeout):
        assert candidate.move.action == "tap" and context["_reference_screen"].fingerprint == screen.fingerprint
        device.screen = frame("red")
        return pre_review()

    result = exercise(device, review, steps, planner=planner, goal=COMPOUND_GOAL)
    assert result["status"] == "stopped" and not device.calls
    assert any(s["action"] == "tap" and s["status"] == "skipped" for s in steps)


@pytest.mark.parametrize("first_foreground", [LAUNCHER, "android.transition"])
def test_icon_launch_binds_the_stable_ready_package_after_loading_for_the_next_step(first_foreground):
    device, steps = AppDevice(resolved=None, opened=first_foreground), []
    evidence = "小红书主界面的发现、消息与底部导航均可见。"

    def plan(screen, context, timeout):
        if not device.calls:
            return app_icon()
        assert context["tool_evidence"] == [dict(number=1, target_app=APP, package=PACKAGE, evidence=evidence)]
        return make_decision("finish", "当前是发现页。")

    def review(screen, candidate, context, timeout):
        if candidate.move.action == "tap":
            return pre_review()
        if context["_model_binding"] is APP_REVIEW:
            assert context["expected_foreground_package"] is None
            assert context["current_foreground_package"] == device.foreground
            if device.foreground != PACKAGE:
                device.foreground = PACKAGE
                device.screen = frame("green")
                return app_review("loading", reason="应用正在加载。")
            return app_review(reason=evidence)
        return guard_verdict(True, "发现页可见。")

    result = exercise(device, review, steps, goal="打开小红书并告诉我当前页面", planner=SimpleNamespace(decide=plan))
    assert result == {"status": "completed", "reason": "当前是发现页。"}
    assert device.calls == [(50, 75)] and steps[-1]["number"] == 2
