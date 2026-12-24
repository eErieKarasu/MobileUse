"""Screen-driven conversations with synthetic frames, decisions and device input."""
from base64 import b64encode
from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
import json
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image
import httpx
import pytest

from mobile.adb import DeviceError
from mobile.device import MobileRuntime
from models.base import ModelError, Reply
from models.remote import RemoteVisionModel
from perception.screenshot import Screenshot, ScreenshotError
from phone_agent.loop import ChatControl, ChatHalted, PhoneChat
from runtime.policy import InvalidGeometry, LowConfidence, SafetyViolation
from core.settings import Limits, ModelSettings, SafetySettings, Settings
from tasks.runner import run_tasks


def frame(color):
    data = BytesIO()
    Image.new("RGB", (101, 151), color).save(data, "PNG")
    return Screenshot.from_png(data.getvalue())


class Device:
    adb = SimpleNamespace(serial="fake-serial")

    def __init__(self):
        self.screen = frame("white")
        self.calls = []
        self.held = False

    @contextmanager
    def acquire_input_control(self):
        self.held = True
        try:
            yield
        finally:
            self.held = False

    def set_deadline(self, deadline):
        pass

    def screenshot(self):
        return self.screen

    def tap(self, x, y):
        assert self.held
        self.calls.append((x, y))
        self.screen = frame("blue")

    def home(self):
        assert self.held
        self.calls.append("home")
        self.screen = frame("blue")


def make_decision(action, message, args=None, **fields):
    return Reply(json.dumps(dict(
        move=dict(action=action, args=args or {}), reason=message, observation="当前页面可见",
        target="目标", target_bounds=fields.pop("target_bounds", dict(left=100, top=100, right=900, bottom=900)
                                                if action == "tap" else None),
        confidence=1., risks=[], completion_evidence=message if action == "finish" else "",
        **fields,
    )), 0, {}, "normalized_1000")


class Model:
    def __init__(self):
        self.seen = []

    def decide(self, screen, context, timeout):
        self.seen.append(screen.fingerprint)
        if not context["actions"]:
            return make_decision("tap", "现在选 5 分钟。", {"x":500, "y":500})
        return make_decision("finish", "已调到 5 分钟。")

    def review(self, screen, decision, context, timeout):
        if context and "goal_check" in context:
            return guard_verdict(True, "画面符合要求", state="ready")
        return guard_verdict(True, "画面符合要求")


def run(device, model, chat, **limits):
    settings = Settings(limits=Limits(max_steps=5, settle_seconds=0, **limits))
    result, = run_tasks(device, model, model, settings, phone_chat=chat)
    return result


def guard_verdict(verified, reason, **overrides):
    fields = dict(allow=True, screen_safe=True, target_safe=True, risks=[], resource="none",
                  reason=reason, completion_verified=verified, same_page=True, target_unchanged=True,
                  background_only_change=False)
    return Reply(json.dumps({**fields, **overrides}), 0, {})


def run_direct_home(device, review, steps, *, goal="回到桌面。", control=None, forbidden=(), **limits):
    settings = Settings(limits=Limits(max_steps=1, settle_seconds=0, **limits),
                        safety=SafetySettings(extra_forbidden=list(forbidden)))
    chat = PhoneChat(goal, [], control or ChatControl(), pytest.fail, on_step=steps.append)
    # Any call to a planner here would be an unexpected round trip.
    result, = run_tasks(device, None, SimpleNamespace(review=review), settings, phone_chat=chat)
    return result


def test_direct_home_reviews_one_image_before_and_after_one_device_input(monkeypatch):
    device, requests, steps = Device(), [], []
    config = ModelSettings(name="offline-guard", api_key_env="MOBILEUSE_TEST_PHONE_CHAT_KEY")
    monkeypatch.setenv(config.api_key_env, "offline-test")
    evidence = "系统桌面上有应用图标和底部固定栏。"

    def handle(request):
        body = json.loads(request.content)
        messages = body["messages"]
        content = messages[-1]["content"]
        context = json.loads(content[0]["text"])
        action = context["candidate"]["move"]["action"]
        assert context["goal"] == "回到桌面。" and "桌面" in messages[0]["content"]
        images = [part["image_url"]["url"] for part in content if part["type"] == "image_url"]
        current_image = b64encode(device.screen.png).decode("ascii")
        assert images == ["data:image/png;base64," + current_image]
        requests.append((action, device.screen.fingerprint))
        if action == "home":
            assert device.calls == []
            verdict = guard_verdict(False, "当前是设置页。")
        else:
            assert action == "finish" and device.calls == ["home"]
            assert steps[-1]["status"] == "verifying"
            # The wallpaper can animate while the guard reviews its current screenshot.
            device.screen = frame("purple")
            verdict = guard_verdict(True, evidence)
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": verdict.raw}}]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        guard = RemoteVisionModel(config, client=client)
        result = run_direct_home(device, guard.review, steps)
    assert result["status"] == "completed"
    assert requests == [("home", frame("white").fingerprint), ("finish", frame("blue").fingerprint)]
    assert device.calls == ["home"] and not device.held
    assert {step["number"] for step in steps} == {1}
    assert steps[-1]["action"] == "home" and steps[-1]["status"] == "verified"
    assert steps[-1]["evidence"] == evidence


def test_direct_home_already_on_launcher_requires_only_one_review():
    device, steps = Device(), []
    evidence = "已看到桌面图标网格和快捷栏。"
    review = Mock(return_value=guard_verdict(True, evidence))
    result = run_direct_home(device, review, steps, goal="返回桌面")
    review.assert_called_once()
    assert result["status"] == "completed" and not device.calls
    assert steps[-1]["status"] == "verified" and steps[-1]["evidence"] == evidence
    assert all(step["status"] not in {"executing", "executed"} for step in steps)


@pytest.mark.parametrize("goal", ["不要回到桌面。", "如果已经保存就回到桌面。", "回到桌面，再打开设置。",
                                  "现在是在桌面吗？", "怎么回到桌面？", "回到桌面？"])
def test_only_an_explicit_standalone_home_command_bypasses_planning(goal):
    device, model = Device(), Model()
    model.decide = Mock(return_value=make_decision("stop", "明白。"))
    result = run(device, model, PhoneChat(goal, [], ChatControl(), pytest.fail))
    model.decide.assert_called_once()
    assert result["status"] == "stopped" and not device.calls


def test_direct_home_guard_still_receives_and_can_enforce_configured_prohibitions():
    device, steps = Device(), []
    forbidden = "有未保存的草稿时禁止离开应用"

    def review(screen, decision, context, timeout):
        assert context["extra_forbidden"] == [forbidden]
        return guard_verdict(False, "当前草稿未保存。", allow=False)

    with pytest.raises(SafetyViolation):
        run_direct_home(device, review, steps, forbidden=[forbidden])
    assert steps[-1]["status"] == "blocked" and not device.calls


@pytest.mark.parametrize(("max_replans", "stabilizes", "home_reviews", "completed"), [
    (0, True, 1, False), (3, True, 2, True), (3, False, 2, False),
])
def test_direct_home_bounds_read_only_rechecks_before_dispatch(max_replans, stabilizes, home_reviews, completed):
    device, steps, reviewed = Device(), [], []

    def review(screen, decision, context, timeout):
        if decision.move.action == "finish":
            return guard_verdict(True, "桌面快捷栏可见。")
        assert not device.calls
        reviewed.append(screen.fingerprint)
        if len(reviewed) == 1:
            device.screen = frame("green")
        elif not stabilizes:
            device.screen = frame("red")
        return guard_verdict(False, "当前是设置页。")

    if completed:
        result = run_direct_home(device, review, steps, max_replans=max_replans)
        assert result["status"] == "completed" and device.calls == ["home"]
    else:
        with pytest.raises(ChatHalted):
            run_direct_home(device, review, steps, max_replans=max_replans)
        assert not device.calls and not any(step["status"] == "verified" for step in steps)
    assert reviewed == [frame(color).fingerprint for color in ("white", "green")[:home_reviews]]
    assert {step["number"] for step in steps} == {1}


def test_direct_home_rejects_an_expired_already_complete_observation():
    device, steps = Device(), []
    device.screen = replace(device.screen, captured_at=device.screen.captured_at - 120)
    with pytest.raises(ChatHalted):
        run_direct_home(device, lambda *_: guard_verdict(True, "桌面图标可见。"), steps)
    assert not device.calls and not any(step["status"] == "verified" for step in steps)


def test_direct_home_does_not_resend_on_device_input_error():
    device, steps = Device(), []

    def failed():
        device.calls.append("home")
        raise OSError("private driver detail")

    device.home = failed
    with pytest.raises(OSError):
        run_direct_home(device, lambda *_: guard_verdict(False, "当前是设置页。"), steps)
    assert device.calls == ["home"] and not device.held
    assert steps[-1]["status"] == "failed" and "private driver detail" not in repr(steps)


@pytest.mark.parametrize("invalid", ["completion_verified", "same_page", "target_unchanged", "expired"])
def test_direct_home_stops_after_one_dispatch_when_the_new_screen_cannot_confirm(invalid):
    device, actions, steps = Device(), [], []

    def home():
        assert device.held
        device.calls.append("home")
        if invalid == "expired":
            device.screen = replace(device.screen, captured_at=device.screen.captured_at - 120)

    def review(screen, decision, context, timeout):
        actions.append(decision.move.action)
        if decision.move.action == "home":
            return guard_verdict(False, "当前是设置页。")
        overrides = {} if invalid == "expired" else {invalid: False}
        return guard_verdict(True, "画面核验结果。", **overrides)

    device.home = home
    with pytest.raises(ChatHalted, match="已向设备发送 Home 键"):
        run_direct_home(device, review, steps)
    assert device.calls == ["home"] and actions.count("home") == 1 and actions.count("finish") <= 1
    assert {step["number"] for step in steps} == {1} and steps[-1]["status"] == "unverified"
    assert not any(step["status"] == "verified" for step in steps)


@pytest.mark.parametrize("failure", ["timeout", "invalid_reply", "disconnect", "unreadable"])
def test_direct_home_keeps_dispatch_receipt_when_visual_review_fails(failure):
    device, steps = Device(), []

    def screenshot():
        if device.calls and failure in {"disconnect", "unreadable"}:
            error = DeviceError if failure == "disconnect" else ScreenshotError
            raise error("private device detail")
        return device.screen

    def review(screen, decision, context, timeout):
        if decision.move.action == "home":
            return guard_verdict(False, "当前是设置页。")
        if failure == "timeout":
            raise ModelError("private provider detail", retryable=True)
        return Reply("private malformed reply", 0, {})

    device.screenshot = screenshot
    with pytest.raises(ChatHalted, match="已向设备发送 Home 键") as stopped:
        run_direct_home(device, review, steps)
    assert "private" not in str(stopped.value) and "private" not in repr(steps)
    assert device.calls == ["home"] and steps[-1]["status"] == "unverified"


@pytest.mark.parametrize("phase", ["home", "finish", "guard_error_after_dispatch"])
def test_direct_home_discards_guard_reply_if_stopped(phase):
    device, control, actions, steps = Device(), ChatControl(), [], []

    def review(screen, decision, context, timeout):
        action = decision.move.action
        actions.append(action)
        if action == phase:
            control.request_stop()
        elif action == "finish" and phase == "guard_error_after_dispatch":
            control.request_stop()
            raise ModelError("provider stopped responding", retryable=True)
        return guard_verdict(action == "finish", "已审查。")

    with pytest.raises(ChatHalted, match="^已停止。$"):
        run_direct_home(device, review, steps, control=control)
    assert not device.held
    assert (actions, device.calls) == ((["home"], []) if phase == "home" else (["home", "finish"], ["home"]))
    assert not any(step["status"] == "verified" for step in steps)


def test_phone_chat_uses_next_screen_and_actual_pixel_target():
    device, model, messages, targets = Device(), Model(), [], []
    def show(screen, x, y, bounds, *, serial):
        targets.append((screen.width, screen.height, x, y, bounds.left, serial))
    chat = PhoneChat("改成 5 分钟", [], ChatControl(), messages.append, show)
    result = run(device, model, chat)
    assert result == {"status":"completed", "reason":"已调到 5 分钟。"}
    assert messages == ["现在选 5 分钟。"]
    assert model.seen == [frame("white").fingerprint, frame("blue").fingerprint]
    assert targets == [(101, 151, 50, 75, 10, "fake-serial")]
    assert device.calls == [(50, 75)] and not device.held


@pytest.mark.parametrize(("fields", "title"), [
    ({"step_title": "进入显示设置"}, "进入显示设置"),
    ({}, "点击 · 目标"),
    ({"step_title": "已成功修改设置"}, "点击 · 目标"),
    ({"step_title": "打开" + "设置" * 20}, "点击 · 目标"),
])
def test_step_title_describes_the_candidate_before_dispatch(fields, title):
    device, model, steps = Device(), Model(), []
    plans = iter([make_decision("tap", "打开页面。", {"x":500, "y":500}, **fields),
                  make_decision("finish", "显示设置已打开。")])
    model.decide = lambda *_: next(plans)
    run(device, model, PhoneChat("打开显示设置", [], ChatControl(), pytest.fail, on_step=steps.append))
    assert [(step["status"], step["title"]) for step in steps if step["action"] == "tap"] == [
        ("reviewing", title), ("executing", title), ("executed", title)]
    assert steps[-1]["title"] == "核对完成结果"


@pytest.mark.parametrize("effect_step", [1, 9])
def test_structured_steps_match_next_frame_to_its_dispatch_and_hide_input(effect_step):
    device, model, messages, steps = Device(), Model(), [], []
    secret = "private draft"

    def decide(screen, context, timeout):
        if not context["actions"]:
            return make_decision("text", "输入关键词。", {"text": secret},
                                 step_title="输入" + secret, expected_change="搜索框显示 " + secret)
        assert context["pending_observation"] == {"number": 1, "expected": "搜索框显示 " + secret}
        return make_decision("finish", "搜索框显示 " + secret,
            observed_effect=dict(number=effect_step, outcome="matched", evidence="搜索框已显示 " + secret))

    model.decide = decide
    def insert(serial, text):
        assert text == secret
        # An executing candidate cannot be reported as already dispatched inside device input.
        assert steps[-1]["status"] == "executing"
        device.screen = frame("blue")
        return True
    chat = PhoneChat("输入搜索词", [], ChatControl(), messages.append, text_input=insert, on_step=steps.append)
    if effect_step != 1:
        with pytest.raises(ChatHalted, match="上一次操作"):
            run(device, model, chat)
        assert not any(s.get("effect") or s["status"] == "verified" for s in steps)
        assert secret not in repr(steps)
        return
    result = run(device, model, chat)
    assert result["status"] == "completed" and secret not in result["reason"] and not messages
    assert secret not in json.dumps(steps, ensure_ascii=False)
    first = [step for step in steps if step["number"] == 1]
    assert first[0]["action"] == "observe" and first[0]["status"] == "reviewing"
    assert [step["status"] for step in first[1:4]] == ["reviewing", "executing", "executed"]
    assert all(not ({"args", "move", "text", "target_bounds"} & step.keys()) for step in steps)
    assert first[-1]["status"] == "executed" and first[-1]["review"] == "画面符合要求"
    assert first[-1]["title"] == "输入…"
    assert first[-1]["effect"] == "matched"
    assert steps[-1]["status"] == "verified" and steps[-1]["action"] == "finish"
    assert "…" in steps[-1]["evidence"]


@pytest.mark.parametrize("stale", [True, False])
def test_unsupported_effect_or_stale_frame_cannot_confirm_a_dispatched_action(stale):
    device, model, steps = Device(), Model(), []
    plans = iter([
        make_decision("tap", "打开设置", {"x":500, "y":500}, expected_change="显示设置页面" if stale else " "),
        make_decision("finish", "设置页面可见", observed_effect=dict(number=1, outcome="matched", evidence="看见设置")),
        make_decision("stop", "停止。"),
    ])
    model.decide = lambda *_: next(plans)
    original = model.review
    def review(screen, decision, context, timeout):
        reply = original(screen, decision, context, timeout)
        data = json.loads(reply.raw)
        data["same_page"] = not (stale and decision.move.action == "finish")
        return Reply(json.dumps(data), 0, {})
    model.review = review
    run(device, model, PhoneChat("打开设置", [], ChatControl(), pytest.fail, on_step=steps.append))
    first = [step for step in steps if step["number"] == 1][-1]
    assert first["status"] == "executed" and "effect" not in first


def test_wait_and_stale_review_are_reported_without_implying_device_input():
    device, model, steps = Device(), Model(), []
    replies = iter([make_decision("tap", "点击。", {"x":500,"y":500}),
                    make_decision("wait", "稍等。", {"seconds":.001}), make_decision("stop", "已停止。")])
    model.decide = lambda *_: next(replies)
    review = model.review
    def review_candidate(screen, decision, context, timeout):
        reply = review(screen, decision, context, timeout)
        data = json.loads(reply.raw)
        data["same_page"] = decision.move.action != "tap"
        return Reply(json.dumps(data), 0, {})
    model.review = review_candidate
    result = run(device, model, PhoneChat("观察", [], ChatControl(), pytest.fail, on_step=steps.append))
    final = {step["number"]: step for step in steps}
    assert [step["status"] for step in final.values()] == ["skipped", "executed", "interrupted"]
    assert final[2]["action"] == "wait" and "effect" not in final[2]
    assert result["status"] == "stopped" and not device.calls


def status_bar_frame(color):
    image = Image.new("RGB", (101, 151), "white")
    image.paste(color, (0, 0, 101, 8))
    data = BytesIO()
    image.save(data, "PNG")
    return Screenshot.from_png(data.getvalue())


@pytest.mark.parametrize("legacy_box", [None, {"left": 100, "top": 100, "right": 900, "bottom": 900}])
def test_finish_confirms_visible_app_after_one_tap_even_if_feed_pixels_change(legacy_box):
    device, model, steps = Device(), Model(), []
    home = frame("white")
    def feed(content):
        image = Image.new("RGB", (101, 151), "white")
        image.paste(content, (10, 30, 90, 120))
        data = BytesIO()
        image.save(data, "PNG")
        return Screenshot.from_png(data.getvalue())
    initial_feed, current_feed = feed("green"), feed("red")
    # The independent review uses the current feed. There is no third capture
    # or new planning round after a read-only result has been confirmed.
    frames = iter([home, home, home, initial_feed, current_feed])
    device.screenshot = lambda: next(frames)
    plans = iter([make_decision("tap", "点击应用。", {"x":500, "y":500}, expected_change="应用首页可见。"),
                  make_decision("finish", "已打开应用。", target_bounds=legacy_box,
                                observed_effect=dict(number=1, outcome="matched", evidence="应用首页可见。"))])
    model.decide = lambda *_: next(plans)
    original_review = model.review
    def review(screen, decision, context, timeout):
        if decision.move.action == "finish":
            assert screen is current_feed and "_reference_screen" not in context
        return original_review(screen, decision, context, timeout)
    model.review = review
    result = run(device, model, PhoneChat("打开应用", [], ChatControl(), pytest.fail, on_step=steps.append),
                 max_replans=0)
    assert result == {"status":"completed", "reason":"已打开应用。"}
    assert steps[-2]["number"] == 1 and steps[-2]["effect"] == "matched"
    assert steps[-1]["status"] == "verified" and steps[-1]["number"] == 2
    assert device.calls == [(50, 75)]


@pytest.mark.parametrize(("action", "reviewed", "cause"), [
    ("tap", frame("blue"), "目标区域"),
    ("tap", status_bar_frame("green"), "画面有变化"),
    ("home", status_bar_frame("green"), "画面有变化"),
])
def test_device_input_keeps_full_frame_checks(action, reviewed, cause):
    device, model, steps = Device(), Model(), []
    frames = iter([status_bar_frame("black"), reviewed, reviewed])
    device.screenshot = lambda: next(frames)
    model.decide = lambda *_: make_decision(action, "查看桌面", {"x": 500, "y": 500} if action == "tap" else {})
    with pytest.raises(ChatHalted, match=cause) as stopped:
        run(device, model, PhoneChat("查看桌面", [], ChatControl(), pytest.fail, on_step=steps.append), max_replans=0)
    assert steps[-1]["status"] == "skipped" and cause in steps[-1]["evidence"]
    assert "这一步未执行" in str(stopped.value)
    assert not device.calls


@pytest.mark.parametrize(("action", "numbers"), [("home", [1, 2]), ("finish", [1, 1])])
def test_expired_observation_on_unchanged_screen_reports_age_and_stops_at_retry_limit(action, numbers):
    device, model, steps = Device(), Model(), []
    device.screen = replace(device.screen, captured_at=device.screen.captured_at - 120)
    model.decide = lambda *_: make_decision(action, "查看桌面")
    with pytest.raises(ChatHalted, match="截图已超过有效时间"):
        run(device, model, PhoneChat("返回桌面并查看天气", [], ChatControl(), pytest.fail, on_step=steps.append),
            max_replans=1)
    assert not device.calls
    assert [step["number"] for step in steps if step["status"] == "skipped"] == numbers


@pytest.mark.parametrize("field", ["allow", "completion_verified"])
def test_sensitive_finish_requires_current_screen_and_independent_confirmation(field):
    device, model, steps = Device(), Model(), []
    model.decide = lambda *_: make_decision("finish", "已完成。")
    def review(screen, decision, context, timeout):
        assert context["goal_check"]["candidate_answer"] == "已完成。"
        return guard_verdict(field != "completion_verified", "付款结果", state="ready", allow=field != "allow")
    model.review = Mock(side_effect=review)
    with pytest.raises(ChatHalted):
        run(device, model, PhoneChat("查看付款结果", [], ChatControl(), pytest.fail, on_step=steps.append),
            max_replans=0)
    model.review.assert_called_once()
    assert steps[-1]["status"] == "unverified" and not any(step["status"] == "verified" for step in steps)


@pytest.mark.parametrize("phase", ["decide", "review", "target"])
def test_stop_during_read_only_work_releases_lease_and_discards_pending_input(phase):
    device, model, control = Device(), Model(), ChatControl()
    entered, release = Event(), Event()
    def block(*args, **kwargs):
        entered.set()
        assert release.wait(2)
    steps = []
    chat = PhoneChat("打开设置", [], control, pytest.fail, on_step=steps.append)
    if phase == "target":
        chat.on_target = block
    else:
        original = getattr(model, phase)
        def blocked(*args):
            block()
            return original(*args)
        setattr(model, phase, blocked)
    def worker():
        with pytest.raises(ChatHalted, match="已停止"):
            run(device, model, chat)
    thread = Thread(target=worker)
    thread.start()
    try:
        assert entered.wait(2) and device.held
        control.stop()
        assert not device.held
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive() and not device.calls
    assert steps[-1]["status"] == "interrupted"


def test_failed_device_input_does_not_publish_an_execution_or_private_diagnostic():
    device, model, steps = Device(), Model(), []
    def fail(*args):
        raise OSError("private driver output")
    device.tap = fail
    with pytest.raises(OSError):
        run(device, model, PhoneChat("打开设置", [], ChatControl(), pytest.fail, on_step=steps.append))
    assert steps[-1]["status"] == "failed" and "private" not in repr(steps)
    assert "实际结果待确认" in steps[-1]["evidence"] and "effect" not in steps[-1]
    assert not any(step["status"] in {"executed", "verified"} for step in steps)


def test_stop_while_input_in_flight_allows_only_that_input():
    device, model, control = Device(), Model(), ChatControl()
    steps = []
    entered, release = Event(), Event()
    def tap(x, y):
        device.calls.append((x, y))
        entered.set()
        assert release.wait(2)
    device.tap = tap
    def worker():
        with pytest.raises(ChatHalted, match="已停止"):
            run(device, model, PhoneChat("打开设置", [], control, pytest.fail, on_step=steps.append))
    thread = Thread(target=worker)
    thread.start()
    try:
        assert entered.wait(2)
        control.request_stop()
    finally:
        release.set()
        control.stop()
        thread.join(2)
    assert not thread.is_alive() and not device.held
    assert device.calls == [(50, 75)] and len(model.seen) == 1
    assert steps[-1]["status"] == "executed" and "effect" not in steps[-1]


def test_unicode_input_uses_existing_mirror_connection_once():
    device, model, inserted = Device(), Model(), []
    plan = model.decide
    model.decide = lambda screen, context, timeout: (plan(screen, context, timeout) if context["actions"]
        else make_decision("text", "正在输入关键词。", {"text":"显示"}))
    def text_input(serial, content):
        assert device.held
        inserted.append((serial, content))
        return True
    chat = PhoneChat("搜索显示", [], ChatControl(), lambda _:None, text_input=text_input)
    assert run(device, model, chat)["status"] == "completed"
    assert inserted == [("fake-serial", "显示")]


def test_ascii_fallback_quotes_text_for_the_android_shell():
    commands = []
    adb = SimpleNamespace(assert_connected=lambda: None, command=lambda *args: commands.append(args))
    device = MobileRuntime(adb)
    device.type_ascii("A & B")
    assert commands == [("shell", "input", "text", "'A%s&%sB'")]
    with pytest.raises(ValueError):
        device.type_ascii("汉字")
    with pytest.raises(ValueError):
        device.type_ascii("%s")
    assert len(commands) == 1


@pytest.mark.parametrize("response_format", ["json_schema", "json_object"])
def test_configured_turn_through_model_gateway_uses_fresh_images_and_user_goal(tmp_path, monkeypatch, response_format):
    from phone_agent import service as phone_chat

    config = tmp_path / "config.yaml"
    config.write_text(f"""
model:
  name: fake-vision
  base_url: https://offline.invalid/v1
  api_key_env: MOBILEUSE_TEST_PHONE_CHAT_KEY
  coordinate_space: normalized_1000
  response_format: {response_format}
limits:
  settle_seconds: 0
""")
    monkeypatch.setenv("MOBILEUSE_TEST_PHONE_CHAT_KEY", "offline-test")
    device, stub, payloads = Device(), Model(), []
    monkeypatch.setattr(phone_chat, "ADB", lambda *_: SimpleNamespace(connect=lambda:"fake-serial"))
    monkeypatch.setattr(phone_chat, "MobileRuntime", lambda _: device)

    def handle(request):
        body = json.loads(request.content)
        assert body['response_format']['type'] == response_format
        if response_format == 'json_schema':
            schema = body['response_format']['json_schema']['schema']
            for obj in (schema, *schema.get('$defs', {}).values()):
                if obj.get('type') == 'object':
                    assert obj['additionalProperties'] is False and set(obj.get('required', [])) == obj['properties'].keys()
                    assert all('default' not in field for field in obj['properties'].values())
        content = body["messages"][1]["content"]
        context = json.loads(content[0]["text"])
        images = [item["image_url"]["url"] for item in content if item["type"] == "image_url"]
        assert all(url.startswith("data:image/png;base64,") for url in images)
        payloads.append((context, images))
        if len(payloads) == 1:
            assert "screen" not in context and not images
            reply = Reply('{"step":{"action":"observe"}}', 0, {})
        elif "candidate" in context:
            reply = stub.review(None, None, context, 1)
        else:
            reply = stub.decide(device.screen, context, 1)
        return httpx.Response(200, json={"choices":[{"finish_reason":"stop","message":{"content":reply.raw}}]})

    monkeypatch.setattr(phone_chat, "RemoteVisionModel", lambda config:
        RemoteVisionModel(config, client=httpx.Client(transport=httpx.MockTransport(handle))))
    history = [{"role":"assistant", "content":"要改成多久？"}]
    steps = []
    result = phone_chat.run_configured_chat(config, "5 分钟", history, ChatControl(), pytest.fail,
                                            expected_serial="fake-serial", on_step=steps.append)
    assert result == {"status":"completed", "reason":"已调到 5 分钟。"}
    assert device.calls == [(50, 75)]
    assert all(ctx["goal"] == "5 分钟" and ctx["conversation"] == history for ctx, _ in payloads)
    # Visual planning and review saw identical pixels after the initial text request.
    payloads = payloads[1:]
    assert [len(images) for _, images in payloads] == [1, 1, 1, 1]
    assert payloads[0][1] == payloads[1][1] and payloads[2][1] == payloads[3][1]
    assert payloads[0][1] != payloads[2][1]
    assert steps[-1]["status"] == "verified"


@pytest.mark.parametrize("failure, message", [
    ("timeout", "回复超时"), ("http", "未能完成请求"), ("body", "无法解析"),
    ("json", "有效的 JSON"), ("schema", "不符合要求"),
])
def test_model_failures_are_distinct_and_never_expose_provider_data(tmp_path, monkeypatch, failure, message):
    from phone_agent import service

    config = tmp_path / "config.yaml"
    config.write_text("model:\n  name: offline\n  api_key_env: MOBILEUSE_TEST_PHONE_CHAT_KEY\n")
    monkeypatch.setenv("MOBILEUSE_TEST_PHONE_CHAT_KEY", "offline-test")
    device = Device()
    monkeypatch.setattr(service, "ADB", lambda *_: SimpleNamespace(connect=lambda: device.adb.serial))
    monkeypatch.setattr(service, "MobileRuntime", lambda _: device)

    def respond(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("PRIVATE")
        if failure in {"http", "body"}:
            return httpx.Response(503 if failure == "http" else 200, text="PRIVATE")
        content = "PRIVATE" if failure == "json" else '{"move":"PRIVATE"}'
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]})

    monkeypatch.setattr(service, "RemoteVisionModel", lambda config:
                        RemoteVisionModel(config, client=httpx.Client(transport=httpx.MockTransport(respond))))
    result = service.run_configured_chat(config, "查看列表", [], ChatControl(), pytest.fail)
    assert result["status"] == "failed" and message in result["reason"]
    assert "PRIVATE" not in str(result) and not device.calls


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (
            LowConfidence("Low confidence", confidence=0.82, min_confidence=0.9),
            "模型对这一步把握不足（置信度 0.82，低于要求 0.90），已停止操作。",
        ),
        (
            LowConfidence("Low confidence"),
            "模型对这一步把握不足，低于安全置信度要求，已停止操作。",
        ),
        (
            InvalidGeometry("Invalid target bounding box"),
            "模型给出的目标区域框无效或超出屏幕范围，已停止操作。",
        ),
        (
            InvalidGeometry("Tap falls outside its target bounding box"),
            "模型给出的点击坐标不在目标区域框内，已停止操作。",
        ),
        (
            SafetyViolation("Planner reported risk: privacy, irreversible"),
            "模型判断这一步存在风险（涉及隐私内容、不可逆操作），已停止操作。",
        ),
        (
            SafetyViolation("Visual guard rejected action: 目标图标被弹窗遮挡"),
            "独立视觉审查未批准这一步（目标图标被弹窗遮挡），已停止操作。",
        ),
        (
            SafetyViolation("Action intersects a configured protected region"),
            "操作位置落入已设置的受保护区域，已停止操作。",
        ),
        (
            SafetyViolation("Missing action target"),
            "模型未说明这一步要操作的目标控件，已停止操作。",
        ),
        (
            SafetyViolation("other internal detail"),
            "我没能确认这一步的目标、位置或授权范围，已停止操作。",
        ),
    ],
)
def test_explain_safety_violation_human_readable(exc, expected):
    from phone_agent.steps import explain_safety_violation

    assert explain_safety_violation(exc) == expected
