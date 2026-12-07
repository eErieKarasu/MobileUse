"""Replay the reported search from the dashboard entry with an entirely offline device."""
from concurrent.futures import Future, ThreadPoolExecutor
import json
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from PIL import Image, ImageDraw

from core.planning import coordinate_bound_schema
from dashboard.chat import ChatManager
from mobile.adb import ADB
from mobile.device import MobileRuntime
from phone_agent import loop, service
from phone_agent.control import ChatControl
from models.base import ModelError, Reply
from phone_agent.decisions import PHONE_MODEL, SEARCH_ENTRY_MODEL
from phone_agent.loop import PhoneChat
from phone_agent.search_visual import SEARCH_FOCUS_REVIEW, SEARCH_FORM_REVIEW
from phone_agent.verification import GOAL_REVIEW
from test_dashboard_chat import await_status
from test_mobile_search_editor import SERVICE, filtered, hidden_keyboard
from test_phone_chat_runtime import frame, guard_verdict, make_decision, run as run_tasks_offline
from test_phone_search import PKG
from test_phone_search_frames import snapshot
from test_phone_search_recovery import OpaqueSearchPage, QUERY, form_review
from test_phone_ui_tree import button, editor, tree, view
from test_phone_verification import goal_review


GOAL = "打开小红书，搜索海边正常穿搭"
ENTRY_BOUNDS = dict(left=50, top=395, right=950, bottom=605)  # normalized_1000
# Search pill geometry from the landscape discovery feed.
DISCOVERY_BAR = dict(left=1040, top=50, right=1274, bottom=86)


def entry_plan(**fields):
    return make_decision("tap", "点击右上角的控件。", {"x": 500, "y": 500},
                         target_bounds=ENTRY_BOUNDS, **fields)


def landscape_feed_frame(number):
    image = Image.new("RGB", (1294, 810), "white")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(tuple(DISCOVERY_BAR.values()), radius=17, fill="#ededed")
    draw.text((1074, 58), f"Suggestion {number}", fill="#777777")
    return snapshot(image)


def landscape_entry_plan():
    schema = coordinate_bound_schema(SEARCH_ENTRY_MODEL.decision_response_schema, "original_pixel")
    decision = schema(move=dict(action="tap", args=dict(x=1157, y=68)), tap_purpose="search_entry",
                      reason="打开可见搜索框。", observation="发现页顶部有搜索栏。", target="搜索栏",
                      expected_change="出现搜索编辑框。", confidence=1., risks=[], completion_evidence="",
                      target_bounds=DISCOVERY_BAR)
    return Reply(decision.model_dump_json(), 0, {})


def check_form_phase(request):
    expected = SEARCH_FOCUS_REVIEW if request["before_input"] else SEARCH_FORM_REVIEW
    assert request["_model_binding"] is expected


def focus_review(device, **fields):
    data = json.loads(form_review(device, **fields).raw)
    for name in ("submit_kind", "submit_label", "submit_bounds"):
        del data[name]
    return Reply(json.dumps(data), 0, {})


class VisualEntry(OpaqueSearchPage):
    def __init__(self):
        super().__init__()
        self.entry_frames = []
        self.overlay_frames = 0

    def search_bar_frame(self, number):
        image = Image.new("RGB", (101, 151), "white")
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((5, 59, 95, 91), radius=6, outline="#666666", fill="#efefef")
        draw.text((11, 69), "Search" if number % 2 else "Summer outfit", fill="#555555")
        return snapshot(image)

    def read_ui_tree(self):
        # The home feed and the editor both have opaque custom controls.
        return tree(view("推荐" if self.page == "home" else "历史记录"))

    def screenshot(self):
        if self.page == "home":
            screen = self.search_bar_frame(len(self.entry_frames) + 1)
            self.entry_frames.append(screen)
            return screen
        if self.page == "overlay":
            self.overlay_frames += 1
            return self.screen
        return super().screenshot()

    def paste(self, serial, value):
        self.observe_dispatch()
        return super().paste(serial, value)

    def tap(self, x, y):
        self.observe_dispatch()
        if self.page == "overlay":
            assert self.held
            self.calls.append("dismiss")
            self.screen = frame("blue")
            self.page = "home"
        elif self.page == "home":
            assert self.held
            self.calls.append("entry")
            self.page = "input"
        else:
            super().tap(x, y)

    def search_editor_state(self, package):
        assert package == PKG
        return "text" if self.focused else None


def start_replay(tmp_path, monkeypatch, *, opens_app=None, mode="complete", goal=GOAL):
    device = VisualEntry()
    planner, guard = Mock(), Mock()
    guard_calls = []
    readback_started, release_reply = Event(), Event()

    # Older replies omit tap_purpose. A multi-step route distinguishes navigation from activation.
    plans = []
    intent = {}
    if mode == "navigation":
        device.page = "overlay"
        plans.append(make_decision("tap", "关闭活动提示。", {"x": 700, "y": 500},
                                   tap_purpose="navigation", expected_change="活动提示消失。"))
        intent["tap_purpose"] = "search_entry"
    plans.append(entry_plan(opens_app=opens_app, **intent))
    planner.decide.side_effect = plans

    def review(screen, candidate, request, timeout):
        assert device.held
        binding = request["_model_binding"]
        if binding is PHONE_MODEL:
            assert candidate.move.action == "tap"
            if device.page == "overlay":
                assert request["action_purpose"] == "navigation"
                guard_calls.append("dismiss")
                return guard_verdict(False, "已看到活动提示的关闭按钮。")
            assert device.page == "home"
            assert request["action_purpose"] == "search_entry"
            reference = request["_reference_screen"]
            assert reference is device.entry_frames[0] and screen is device.entry_frames[1]
            assert reference.target_difference(screen, candidate.target_bounds, include_context=False) > .015
            guard_calls.append("entry")
            return guard_verdict(False, "已看到应用内的搜索入口。")
        if binding is GOAL_REVIEW:
            assert device.page == "results"
            assert request["goal"] == goal and request["expected_foreground_package"] == PKG
            guard_calls.append("results")
            return goal_review(reason="已显示本次关键词对应的结果列表。")
        check_form_phase(request)
        assert device.page == "input"
        assert QUERY not in repr(request) and QUERY not in repr(candidate)
        if not device.focused:
            # This is the observation immediately after a real, successful tap.
            guard_calls.append("keyboard pending")
            return focus_review(device, focused_search=False)
        if not device.value:
            guard_calls.append("placeholder")
            assert request["before_input"]
            return focus_review(device, contents="placeholder", field_value=None)
        assert device.value == QUERY
        assert not request["before_input"]
        guard_calls.append("readback")
        if mode == "cancel":
            readback_started.set()
            assert release_reply.wait(5)
        if mode == "wrong readback":
            return form_review(device, field_value=QUERY[:-1])
        return form_review(device)

    def advance(control, seconds):
        control.check()
        if seconds > 0 and "keyboard pending" in guard_calls:
            device.focused = True

    guard.review.side_effect = review
    rounds = 4 if mode == "navigation" else 3
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, advance, rounds, goal=goal)
    replay.calls = guard_calls
    replay.readback_started = readback_started
    replay.release_reply = release_reply
    return replay


def start_dashboard(tmp_path, monkeypatch, device, planner, guard, advance, rounds, *, goal=GOAL,
                    after_target=None, after_step=None, prepare_search_replacement=None, read_search_text=None,
                    read_search_completions=None):
    worker_returned = Future()
    config = tmp_path / "config.yaml"
    config.write_text(f"model:\n  name: planner\nguard_model:\n  name: guard\nlimits:\n  settle_seconds: 0\n  max_steps: {rounds}\n")
    monkeypatch.setattr(ChatControl, "wait", advance)
    monkeypatch.setattr(service, "ADB", lambda *_: SimpleNamespace(connect=lambda: device.adb.serial))
    monkeypatch.setattr(service, "MobileRuntime", lambda _: device)
    monkeypatch.setattr(service, "RemoteVisionModel", lambda config: {"planner": planner, "guard": guard}[config.name])
    reader = SimpleNamespace(read=read_search_text or (lambda *args, **kwargs: None),
                             has_completions=read_search_completions)
    monkeypatch.setattr(service, "SearchTextReader", lambda *args, **kwargs: reader)

    def run(*args, **kwargs):
        if after_step:
            publish_step = kwargs["on_step"]

            def on_step(step):
                publish_step(step)
                after_step(step)

            kwargs["on_step"] = on_step
        if after_target:
            publish = kwargs["on_target"]

            def on_target(*values, **fields):
                publish(*values, **fields)
                after_target()

            kwargs["on_target"] = on_target
        try:
            result = service.run_configured_chat(*args, **kwargs)
        except Exception as exc:
            worker_returned.set_exception(exc)
            raise
        worker_returned.set_result(result)
        return result

    chat = ChatManager(config, run=run, text_input=device.paste, prepare_search_replacement=prepare_search_replacement)
    turn_id = str(uuid4())
    bound_steps = []

    def current_step():
        execution = chat.snapshot(device.adb.serial, turn_id)["execution"]
        bound_steps.append(execution["steps"][-1])

    device.observe_dispatch = current_step
    chat.start(dict(request_id=turn_id, text=goal, expected_serial=device.adb.serial))
    return SimpleNamespace(chat=chat, device=device, planner=planner, turn=turn_id,
                           finished=worker_returned, bound_steps=bound_steps)


@pytest.mark.parametrize(("goal", "opens_app"), [(GOAL, None), (GOAL, "null"), ("搜索海边正常穿搭", None)],
                         ids=["open-and-search", "string-null", "search-current-app"])
def test_dashboard_visual_search_completes_after_keyboard_arrives(tmp_path, monkeypatch, goal, opens_app):
    replay = start_replay(tmp_path, monkeypatch, opens_app=opens_app, goal=goal)
    replay.finished.result(timeout=5)
    execution = await_status(replay.chat, "completed")["execution"]
    tap, = [step for step in execution["steps"] if step["action"] == "tap"]
    assert tap["effect"] == "matched"
    assert tap["evidence"] == ("设备已接收入口点击。原图 101×151 像素，点击点 (50, 75)，定位框从 (5, 59) 到 (95, 91)。"
                                "已在目标应用的搜索框中核对完整关键词。")
    assert replay.device.calls == ["entry", "text", "submit"] and not replay.device.held
    assert len(replay.device.entry_frames) == 2
    assert replay.device.resolutions == (["小红书"] if goal == GOAL else [])
    replay.planner.decide.assert_called_once()
    assert replay.calls == ["entry", "keyboard pending", "placeholder", "readback", "results"]
    entry, paste, submit = replay.bound_steps
    assert all(row["status"] == "executing" for row in [entry, paste, submit])
    assert "搜索框" in entry["expected"] and "原词" in paste["expected"] and "结果" in submit["expected"]
    assert paste["number"] == submit["number"] and paste["action"] == submit["action"] == "search"
    steps = execution["steps"]
    assert execution["id"] == replay.turn and execution["goal"] == goal
    if goal == GOAL:
        assert steps[0]["action"] == "launch_app" and steps[0]["status"] == "verified"
    assert [row["status"] for row in steps if row["action"] == "tap"] == ["executed"]
    assert steps[-1]["action"] == "search" and steps[-1]["status"] == "verified"
    assert QUERY not in repr(steps) and "null" not in repr(steps)
    assert [s["number"] for s in steps] == list(range(1, 1 + len(steps)))


def test_partial_readback_stops_search_without_retyping_or_submitting(tmp_path, monkeypatch):
    replay = start_replay(tmp_path, monkeypatch, mode="wrong readback")
    replay.finished.result(timeout=5)
    steps = await_status(replay.chat, "stopped")["execution"]["steps"]
    assert steps[-1]["action"] == "search" and steps[-1]["status"] == "unverified"
    assert replay.device.calls == ["entry", "text"] and not replay.device.held
    assert "readback" in replay.calls and "results" not in replay.calls
    replay.planner.decide.assert_called_once()


@pytest.mark.parametrize(("goal", "visual_entry", "valid_receiver"), [
    (GOAL, True, True), ("搜索" + QUERY, True, True), (GOAL, False, True),
    (GOAL, True, False), (GOAL, False, False),
], ids=["open-and-search", "search-current-app", "native-entry", "visual-entry-to-number", "native-entry-to-number"])
def test_discovery_feed_editor_report_before_and_after_opening_search(
        tmp_path, monkeypatch, goal, visual_entry, valid_receiver):
    device = VisualEntry() if visual_entry else OpaqueSearchPage()
    home = filtered(hidden_keyboard().replace("0x80001", "0x0").replace("mInputStarted=true", "mInputStarted=false"))
    form = filtered(SERVICE if valid_receiver else SERVICE.replace("0x80001", "0x2"))
    adb = Mock(spec=ADB)
    adb.command.side_effect = lambda *args: home if device.page == "home" else form
    runtime = MobileRuntime(adb)
    device.search_editor_snapshot = runtime.search_editor_snapshot
    device.search_editor_observation = runtime.search_editor_observation

    planner, guard = Mock(), Mock()
    planner.decide.return_value = landscape_entry_plan()
    if visual_entry:
        device.search_bar_frame = landscape_feed_frame

    def review(screen, candidate, request, timeout):
        binding = request["_model_binding"]
        if binding is PHONE_MODEL:
            assert visual_entry and device.page == "home" and request["action_purpose"] == "search_entry"
            assert candidate.target_bounds.model_dump() == DISCOVERY_BAR
            return guard_verdict(False, "发现页的搜索入口可用。")
        assert valid_receiver
        if binding is GOAL_REVIEW:
            assert device.page == "results" and device.value == QUERY
            return goal_review()
        check_form_phase(request)
        assert device.page == "input" and request["system_search_editor"] == "search"
        return form_review(device, before_input=request["before_input"])

    def advance(control, seconds):
        control.check()
        if device.page == "input":
            device.focused = True

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, advance, 3, goal=goal)
    result = replay.finished.result(timeout=5)
    assert result["status"] == ("completed" if valid_receiver else "stopped")
    step = await_status(replay.chat, result["status"])["execution"]["steps"][-1]
    entry = "entry" if visual_entry else "open"
    assert device.calls == ([entry, "text", "submit"] if valid_receiver else [entry])
    assert not device.held and planner.decide.call_count == int(visual_entry)
    if valid_receiver:
        assert step["status"] == "verified"
        assert guard.review.call_args.args[2]["_model_binding"] is GOAL_REVIEW
    else:
        assert "输入框类型不适用于普通搜索" in result["reason"]
        assert step["status"] == "unverified" and guard.review.call_count == int(visual_entry)


@pytest.mark.parametrize(("fault", "plan_count", "review_count", "status"), [
    ("invalid plan", 2, 1, "completed"), ("temporary request failure", 2, 1, "completed"),
    ("invalid review", 2, 2, "completed"), ("persistent invalid plan", 4, 0, "stopped"),
    ("request rejected", 1, 0, "stopped"),
])
def test_compact_search_on_landscape_discovery_feed(tmp_path, monkeypatch, fault, plan_count, review_count, status):
    goal = "打开小红书搜索海边正常穿搭"
    bounds = DISCOVERY_BAR
    device, planner, guard = VisualEntry(), Mock(), Mock()
    device.foreground = "example.launcher"
    plans, reviews = [], []
    invalid = Reply('{"private-provider-field":true}', 0, {})

    def plan(screen, context, timeout):
        assert context["_model_binding"] is SEARCH_ENTRY_MODEL
        assert context["stage"] == "locate_search_entry" and context["goal"] == goal
        assert device.foreground == PKG and device.page == "home"
        plans.append(screen)
        if fault == "persistent invalid plan" or (fault == "invalid plan" and len(plans) == 1):
            return invalid
        if fault == "temporary request failure" and len(plans) == 1:
            raise ModelError("private-provider-field", retryable=True)
        if fault == "request rejected":
            raise ModelError("private-provider-field", retryable=False)
        # Exercise the actual short wire contract, including the conversion to a PhoneDecision.
        return landscape_entry_plan()

    def review(screen, candidate, context, timeout):
        binding = context["_model_binding"]
        if binding is PHONE_MODEL:
            assert context["action_purpose"] == "search_entry" and context["_reference_screen"] is plans[-1]
            assert candidate.target_bounds.model_dump() == bounds and screen is not plans[-1]
            reviews.append(screen)
            return invalid if fault == "invalid review" and len(reviews) == 1 else guard_verdict(False, "入口可见。")
        if binding in (SEARCH_FOCUS_REVIEW, SEARCH_FORM_REVIEW):
            check_form_phase(context)
            return form_review(device)
        assert binding is GOAL_REVIEW and device.page == "results" and device.value == QUERY
        return goal_review(reason="原词和结果列表可见。")

    tap = device.tap

    def tap_control(x, y):
        if device.page == "home":
            assert bounds["left"] < x < bounds["right"] and bounds["top"] < y < bounds["bottom"]
            device.focused = True
        tap(x, y)

    device.search_bar_frame, device.tap = landscape_feed_frame, tap_control
    planner.decide.side_effect, guard.review.side_effect = plan, review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda control, _: control.check(), 7, goal=goal)
    result = replay.finished.result(timeout=8)
    assert result["status"] == status
    steps = await_status(replay.chat, status)["execution"]["steps"]
    assert len({s.fingerprint for s in plans}) == len(plans) == plan_count
    assert len(reviews) == review_count
    assert device.calls == [("launch", PKG)] + ([] if status == "stopped" else ["entry", "text", "submit"])
    assert steps[0]["status"] == "verified" and not device.held
    phase = "复核搜索入口" if fault == "invalid review" else "定位搜索入口"
    cause = "请求失败" if "request" in fault else "回复格式无效"
    assert phase in steps[1]["evidence"] and cause in steps[1]["evidence"]
    if status == "stopped":
        assert phase in result["reason"] and cause in result["reason"]
    else:
        assert steps[-1]["action"] == "search" and steps[-1]["status"] == "verified"
    assert QUERY not in repr(steps) and "private-provider-field" not in repr(steps)


def test_dashboard_cancel_fences_an_outstanding_search_readback(tmp_path, monkeypatch):
    replay = start_replay(tmp_path, monkeypatch, mode="cancel")
    try:
        assert replay.readback_started.wait(5)
        stopped = replay.chat.stop(dict(turn_id=replay.turn, expected_serial=replay.device.adb.serial))
        assert stopped["status"] == "stopped" and not replay.device.held
        assert stopped["execution"]["steps"][-1]["status"] == "interrupted"
    finally:
        replay.release_reply.set()
    replay.finished.result(timeout=5)
    assert replay.device.calls == ["entry", "text"]
    assert replay.calls[-1] == "readback"
    row = replay.chat.snapshot(replay.device.adb.serial, replay.turn)["execution"]["steps"][-1]
    assert row["receipts"] == ["输入搜索词"] and QUERY not in repr(row)
    replay.planner.decide.assert_called_once()


def test_dashboard_navigation_precedes_search_activation(tmp_path, monkeypatch):
    replay = start_replay(tmp_path, monkeypatch, mode="navigation")
    replay.finished.result(timeout=5)
    steps = await_status(replay.chat, "completed")["execution"]["steps"]
    assert replay.device.calls == ["dismiss", "entry", "text", "submit"]
    assert replay.calls == ["dismiss", "entry", "keyboard pending", "placeholder", "readback", "results"]
    assert replay.planner.decide.call_count == 2
    assert replay.device.overlay_frames == 3 and len(replay.device.entry_frames) == 2
    dismissal, entry, paste, submit = replay.bound_steps
    assert "活动提示" in dismissal["expected"] and "搜索框" in entry["expected"]
    assert dismissal["number"] < entry["number"] < paste["number"] == submit["number"]
    assert steps[-1]["action"] == "search" and steps[-1]["status"] == "verified"


@pytest.mark.parametrize("action", ["finish", "stop"])
def test_unresolved_search_app_can_use_readonly_visual_evidence_or_stop(action):
    device, model, steps = VisualEntry(), Mock(), []
    device.resolved = None
    device.page = "results"
    device.value = QUERY
    candidate = dict(success_criteria="小红书标识、完整原词和对应的结果列表均可见。",
                     candidate_answer="已显示目标搜索结果。")
    model.decide.side_effect = [make_decision(action, "检查当前画面。", goal_check=candidate if action == "finish" else None)]

    def review(screen, proposal, context, timeout):
        assert context["_model_binding"] is GOAL_REVIEW and context["goal"] == GOAL
        assert device.held and device.page == "results" and device.value == QUERY
        return goal_review(reason="画面显示应用标识、原词和结果列表。")

    model.review.side_effect = review
    chat = PhoneChat(GOAL, [], ChatControl(), pytest.fail, text_input=device.paste, on_step=steps.append)
    result = run_tasks_offline(device, model, chat)
    assert result["status"] == ("completed" if action == "finish" else "stopped")
    assert model.review.call_count == (1 if action == "finish" else 0)
    assert not device.calls and not device.held
    model.decide.assert_called_once()


@pytest.mark.parametrize("condition", ["cancel", "foreground switch", "window switch", "late expiry",
                                        "covered entry", "target moved", "page changed"])
def test_dashboard_fences_the_reviewed_entry_before_dispatch(tmp_path, monkeypatch, condition):
    device = VisualEntry()
    entered, release = Event(), Event()
    planner, guard = Mock(), Mock()
    planner.decide.side_effect = [entry_plan(tap_purpose="search_entry")]
    elapsed = 0
    window = b"search-window"
    if condition in {"window switch", "late expiry"}:
        def foreground_window(package):
            nonlocal elapsed
            assert package == PKG
            if condition == "late expiry" and guard.review.called:
                # Android replies slowly after the model has approved a fresh frame.
                elapsed = 101
            return window
        device.foreground_window = foreground_window
        monkeypatch.setattr(loop, "monotonic", lambda: monotonic() + elapsed)

    def show_target():
        nonlocal window
        if condition == "window switch":
            assert guard.review.called and not device.calls
            window = b"dialog-in-same-package"

    def review(screen, candidate, context, timeout):
        assert context["action_purpose"] == "search_entry"
        assert context["_reference_screen"] is device.entry_frames[0] and screen is device.entry_frames[1]
        assert device.held and not device.calls
        if condition == "cancel":
            entered.set()
            assert release.wait(5)
        elif condition == "foreground switch":
            device.foreground = "other.app"
        elif condition == "covered entry":
            return guard_verdict(False, "搜索入口已被浮层覆盖。", target_safe=False, allow=False)
        elif condition == "target moved":
            return guard_verdict(False, "入口已改变位置。", allow=False, target_unchanged=False)
        elif condition == "page changed":
            return guard_verdict(False, "页面已切换。", same_page=False)
        return guard_verdict(False, "当前搜索入口无遮挡。")

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda control, _: control.check(), 2, after_target=show_target)
    if condition == "cancel":
        try:
            assert entered.wait(5)
            assert replay.chat.stop(dict(turn_id=replay.turn))["status"] == "stopped"
            assert not device.held
        finally:
            release.set()
    result = replay.finished.result(timeout=5)
    execution = await_status(replay.chat, result["status"])["execution"]
    last = execution["steps"][-1]
    assert len(device.entry_frames) == 2 and not replay.bound_steps
    assert not device.calls and not device.held
    assert last["action"] == "tap" and not last.get("receipts")
    if condition == "cancel":
        assert last["status"] == "interrupted"
    elif condition == "foreground switch":
        assert last["status"] in {"skipped", "unverified"} and "前台" in last["evidence"]
    elif condition in {"window switch", "late expiry"}:
        assert last["status"] == "skipped"
        assert ("窗口" if condition == "window switch" else "有效时间") in last["evidence"]
    elif condition == "covered entry":
        assert last["status"] == "blocked"
    else:
        assert last["status"] == "skipped" and "独立审查" in last["evidence"]
    planner.decide.assert_called_once()
    guard.review.assert_called_once()


@pytest.mark.parametrize("control", ["stable", "rotating suggestion", "replaced", "oversized", "overlapping"])
def test_dashboard_reviews_and_dispatches_the_same_entry_point(tmp_path, monkeypatch, control):
    device = VisualEntry()
    planner, guard = Mock(), Mock()
    point = (10, 63)  # The visual planner's point is close to the edge of the pill.
    center = (49, 75)
    snapped = control in {"stable", "rotating suggestion", "replaced"}
    expected = center if snapped else point
    planner.decide.side_effect = [make_decision("tap", "打开顶部搜索栏。", {"x": 100, "y": 420},
                                                target_bounds=ENTRY_BOUNDS, tap_purpose="search_entry")]
    control_id = "top_pill"
    label = "如何分享照片"

    def current_tree():
        box = "[0,0][101,151]" if control == "oversized" else "[9,61][90,89]"
        nodes = [button(label, resource_id=control_id, bounds=box)]
        if control == "overlapping":
            nodes.append(button("附近", resource_id="other", bounds=box))
        nodes.append(button("分享", bounds="[96,5][101,30]"))
        return tree(*nodes)

    def review(screen, candidate, request, timeout):
        assert request["action_purpose"] == "search_entry"
        assert (candidate.move.args.x, candidate.move.args.y) == expected
        return guard_verdict(False, "当前搜索入口无遮挡。")

    def show_target():
        nonlocal control_id, label
        if control == "replaced":
            control_id = "replacement"
        elif control == "rotating suggestion":
            label = "今日推荐"

    guard.review.side_effect = review
    device.tap = Mock(wraps=device.tap)
    device.read_ui_tree = current_tree
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda c, _: c.check(), 2,
                             after_target=show_target)
    result = replay.finished.result(timeout=5)
    steps = await_status(replay.chat, result["status"])["execution"]["steps"]
    tap, = [step for step in steps if step["action"] == "tap"]
    guard.review.assert_called_once()
    assert len(device.entry_frames) == 2
    if control in {"rotating suggestion", "replaced"}:
        device.tap.assert_not_called()
        assert tap["status"] == "skipped" and "搜索入口控件已改变" in tap["evidence"]
    else:
        device.tap.assert_called_once_with(*expected)
        assert tap["status"] == "executed" and f"点击点 {expected}" in tap["evidence"]
    log, = (tmp_path / "logs" / "phone-search").glob("*.jsonl")
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    entry, = [r for r in rows if r["stage"] == "SEARCH_ENTRY"]
    assert entry["reported_point"] == [100, 420] and entry["candidate_point"] == list(point)
    assert entry["dispatch_point"] == (list(expected) if device.tap.called else None)
    frame_dir = (log.parent / entry["frame_manifest"]).parent
    assert (frame_dir / "screen.png").read_bytes() == device.entry_frames[0].png
    assert (frame_dir / "review.png").read_bytes() == device.entry_frames[1].png


@pytest.mark.parametrize("conflict", ["action at visual point", "checkable", "action label on button",
                                      "conflict appears after review", "action at snapped center"])
def test_dashboard_blocks_native_action_under_search_entry_point(tmp_path, monkeypatch, conflict):
    device, planner, guard = VisualEntry(), Mock(), Mock()
    planner.decide.return_value = make_decision("tap", "打开顶部搜索栏。", {"x": 100, "y": 420},
                                                target_bounds=ENTRY_BOUNDS, tap_purpose="search_entry")
    guard.review.return_value = guard_verdict(False, "顶部搜索栏无遮挡。")
    opaque = device.read_ui_tree

    def current_tree():
        if conflict == "conflict appears after review" and not guard.review.called:
            return opaque()
        if conflict == "action label on button":
            target = button("", resource_id="a0", bounds="[9,61][90,89]")
            target.append(view("分享，按钮", bounds="[30,65][60,82]"))
            return tree(target)
        if conflict == "action at snapped center":
            # The proposed tap is outside the button, but the snapped center would hit it.
            return tree(button("分享", resource_id="a0", bounds="[14,62][89,88]"))
        # A tiny control under the proposed point cannot qualify as the whole search pill.
        if conflict == "checkable":
            return tree(view("", checkable="true", bounds="[7,60][13,67]"))
        return tree(button("推荐", resource_id="menuShare", bounds="[7,60][13,67]"))

    device.read_ui_tree = current_tree
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda c, _: c.check(), 2)
    result = replay.finished.result(timeout=5)
    steps = await_status(replay.chat, result["status"])["execution"]["steps"]
    tap, = [step for step in steps if step["action"] == "tap"]
    assert tap["status"] == "skipped" and "用于其他操作" in tap["evidence"]
    assert guard.review.call_count == int(conflict == "conflict appears after review")
    assert not device.calls and not device.held


@pytest.mark.parametrize("exposes_field", [True, False])
def test_dispatched_activation_waits_without_tapping_the_unfocused_editor_again(tmp_path, monkeypatch, exposes_field):
    from phone_agent import search
    from phone_agent.changes import ChangeWatch

    class UnfocusedEditor(VisualEntry):
        reads = 0

        def read_ui_tree(self):
            if self.page == "input":
                self.reads += 1
                if exposes_field:
                    return tree(editor(focused="false", clickable="true", hint="搜索",
                                       bounds="[16,40][266,82]"))
            return super().read_ui_tree()

        def screenshot(self):
            if self.page == "input":
                image = self.surface.copy()
                image.paste("white", (0, 480, image.width, image.height))
                return snapshot(image)
            return super().screenshot()

        def tap_ui_target(self, x, y):
            self.calls.append("focus")

    device = UnfocusedEditor()
    guard, planner = Mock(), Mock()
    waits = []
    planner.decide.side_effect = [entry_plan(tap_purpose="search_entry")]
    wait_reads = []
    until, inspect = ChangeWatch.wait_until, search.inspect_form

    def wait_for_focus(watch, probe, **kwargs):
        found = until(watch, probe, **kwargs)
        if device.page == "input":
            wait_reads.append(device.reads)
        return found

    def inspect_after_wait(*args, **kwargs):
        assert device.reads == wait_reads[-1]  # The final native probe already ruled out a separate field.
        return inspect(*args, **kwargs)

    monkeypatch.setattr(ChangeWatch, "wait_until", wait_for_focus)
    monkeypatch.setattr(search, "inspect_form", inspect_after_wait)

    def advance(control, seconds):
        control.check()
        if device.page == "input" and seconds > 0:
            waits.append(seconds)

    def review(screen, candidate, context, timeout):
        if context["_model_binding"] is PHONE_MODEL:
            return guard_verdict(False, "入口无遮挡。")
        assert context["_model_binding"] is SEARCH_FOCUS_REVIEW
        assert waits and context["system_search_editor"] is None
        assert screen.image().crop((0, 480, screen.width, screen.height)).getextrema() == ((255, 255),) * 3
        return form_review(device, focused_search=False)

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, advance, 3)
    assert replay.finished.result(timeout=5)["status"] == "stopped"
    steps = await_status(replay.chat, "stopped")["execution"]["steps"]
    assert [s["status"] for s in steps if s["action"] == "tap"] == ["executed"]
    assert device.calls == ["entry"] and not device.held
    assert steps[-1]["status"] == "unverified" and not steps[-1].get("receipts")
    assert "未确认唯一搜索焦点" in steps[-1]["attempts"][-1]["reason"]
    planner.decide.assert_called_once()


@pytest.mark.parametrize("settles", [True, False], ids=["old-field-clears", "old-field-persists"])
def test_visual_search_entry_waits_for_the_ime_to_report_its_new_field(tmp_path, monkeypatch, settles):
    from mobile.ime import EditorBlock

    device, planner, guard = VisualEntry(), Mock(), Mock()
    planner.decide.return_value = entry_plan(tap_purpose="search_entry")
    observations = []

    def editor_observation(package):
        if device.page != "input":
            return None, None
        observations.append(device.focused)
        return ("text", None) if device.focused else ("blocked", EditorBlock.FIELD)

    def advance(control, seconds):
        control.check()
        if settles and seconds > 0 and observations:
            device.focused = True

    def review(screen, candidate, context, timeout):
        binding = context["_model_binding"]
        if binding is PHONE_MODEL:
            return guard_verdict(False, "可见搜索入口。")
        if binding is GOAL_REVIEW:
            assert device.page == "results" and device.value == QUERY
            return goal_review()
        assert device.focused
        return form_review(device, before_input=context["before_input"])

    device.search_editor_observation = editor_observation
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, advance, 3)
    status = "completed" if settles else "stopped"
    assert replay.finished.result(timeout=5)["status"] == status
    step = await_status(replay.chat, status)["execution"]["steps"][-1]
    assert "等待搜索入口切换输入框" in step["attempts"][0]["reason"]
    assert device.calls == (["entry", "text", "submit"] if settles else ["entry"])
    if not settles:
        assert observations == [False, False] and "输入框类型不适用" in step["attempts"][-1]["reason"]
        assert not step.get("receipts")
    planner.decide.assert_called_once()


@pytest.mark.parametrize("change", ["none", "same target", "another focus", "field moved", "button lost",
                                    "receiver changed", "window changed", "window changed after focus", "focus stayed off",
                                    "previous field", "persistent field"])
def test_dispatched_entry_can_focus_a_distinct_native_search_field_once(tmp_path, monkeypatch, change):
    class InactiveEditor(VisualEntry):
        def __init__(self):
            super().__init__()
            self.validate_focus = False
            self.seen_previous_field = False
            self.adb = Mock(spec=ADB, serial="fake-serial")
            self.runtime = MobileRuntime(self.adb)

        def foreground_window(self, package):
            if self.focused and change == "window changed after focus":
                return b"new editor window"
            return b"changed" if self.validate_focus and change == "window changed" else self.page.encode()

        def search_editor_snapshot(self, package):
            report = SERVICE if self.focused else SERVICE.replace("mInputStarted=true", "mInputStarted=false")
            if (self.page == "input" and change in {"previous field", "persistent field"}
                    and (not self.focused or not self.seen_previous_field or change == "persistent field")):
                # The app UI can move focus before its IME replaces the preceding EditorInfo.
                report = report.replace("inputType=0x80001", "inputType=0x2")
                self.seen_previous_field = self.focused
            if self.validate_focus and change == "receiver changed":
                report = SERVICE.replace(PKG, "other.app")
            self.adb.command.return_value = filtered(report)
            return self.runtime.search_editor_snapshot(package)

        def read_ui_tree(self):
            if self.page != "input":
                return super().read_ui_tree()
            bounds = "[24,40][270,82]" if self.validate_focus and change == "field moved" else "[16,40][266,82]"
            nodes = [editor(self.value, hint="搜索", focused=str(self.focused).lower(), clickable="true", bounds=bounds)]
            if not (self.validate_focus and change == "button lost"):
                nodes.append(button("搜索", bounds="[277,40][337,82]"))
            if change == "another focus":
                nodes.append(button("设置", focused="true", bounds="[10,250][60,300]"))
            return tree(*nodes)

        def tap_ui_target(self, x, y):
            assert self.held and self.page == "input"
            if not self.focused:
                assert (x, y) == (141, 61)
                self.calls.append("focus")
                self.focused = change != "focus stayed off"
            else:
                assert self.value == QUERY and (x, y) == (307, 61)
                self.calls.append("submit")
                self.page = "results"

    device, planner, guard = InactiveEditor(), Mock(), Mock()
    if change == "same target":
        planner.decide.return_value = entry_plan(tap_purpose="search_entry")  # Inside the later editor.
    else:
        device.search_bar_frame = landscape_feed_frame
        planner.decide.return_value = landscape_entry_plan()

    def review(screen, candidate, context, timeout):
        if context["_model_binding"] is PHONE_MODEL:
            return guard_verdict(False, "入口无遮挡。")
        assert context["_model_binding"] is GOAL_REVIEW and device.page == "results"
        return goal_review()

    def after_step(step):
        if step["status"] == "executing" and step.get("observation") == "聚焦搜索框":
            device.validate_focus = True

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda control, _: control.check(),
                             3, after_step=after_step)
    status = replay.finished.result(timeout=5)["status"]
    step = await_status(replay.chat, status)["execution"]["steps"][-1]
    success = change in {"none", "previous field"}
    assert status == ("completed" if success else "stopped")
    expected = ["entry"]
    if success or change in {"focus stayed off", "window changed after focus", "persistent field"}:
        expected.append("focus")
    if success:
        expected.extend(["text", "submit"])
        assert step["receipts"] == ["聚焦搜索框", "输入搜索词", "点击搜索按钮"]
    if change == "persistent field":
        assert "输入框类型不适用" in step["attempts"][-1]["reason"] and step["receipts"] == ["聚焦搜索框"]
    assert device.calls == expected and not device.held
    planner.decide.assert_called_once()


class ReportedEditor(VisualEntry):
    """The editor is exposed in the app tree; the keyboard reports its actual Android type."""
    key = dict(left=278, top=679, right=349, bottom=735)
    keyboard = dict(left=0, top=480, right=359, bottom=759)

    def __init__(self, report, *, app_button=True):
        super().__init__()
        self.page, self.focused = "input", True
        self.app_button = app_button
        self.read_values = []
        self.adb = Mock(spec=ADB, serial="fake-serial")
        self.adb.command.return_value = filtered(report)
        runtime = MobileRuntime(self.adb)
        self.search_editor_observation = runtime.search_editor_observation
        self.search_editor_active = runtime.search_editor_active
        # The hierarchy exposes a clickable search key even when EditorInfo disagrees.
        self.ime = True
        if not app_button:
            draw = ImageDraw.Draw(self.surface)
            draw.rectangle(tuple(self.submit_box.model_dump().values()), fill="white")
            draw.rectangle(tuple(self.key.values()), fill="#158564")

    def native_field(self):
        return editor(self.value, hint="搜索", resource_id=f"{PKG}:id/{self.field_id}", bounds="[16,40][266,82]")

    def read_ui_tree(self):
        if self.page != "input":
            return tree(view("搜索结果"))
        self.read_values.append(self.value)
        controls = [self.native_field()]
        if self.app_button:
            controls.append(button("搜索", bounds="[277,40][337,82]"))
        return tree(*controls)

    def screenshot(self):
        if self.page != "results":
            return super().screenshot()
        image = Image.new("RGB", self.surface.size, "white")
        draw = ImageDraw.Draw(image)
        draw.text((16, 40), self.value, fill="black")
        for y in (125, 265, 405):
            draw.rectangle((16, y, 335, y + 110), fill="#dde6ec")
        return snapshot(image)

    def tap_ui_target(self, x, y):
        self.tap(x, y)

    def tap(self, x, y):
        if self.key["left"] <= x <= self.key["right"] and self.key["top"] <= y <= self.key["bottom"]:
            self.calls.append("keyboard-tap")
            return
        assert self.app_button and QUERY in self.read_values
        super().tap(x, y)


@pytest.mark.parametrize(("case", "already_focused"), [
    (case, already_focused)
    for case in ("new window", "replaced navigation", "same window without navigation", "home had editor",
                 "missing submit", "persistent TYPE_NULL", "focus review denied")
    for already_focused in (False, True)
] + [("settles while waiting", True)])
def test_dashboard_type_null_after_entry_requires_a_new_editing_surface(tmp_path, monkeypatch, case, already_focused):
    class NullEditor(VisualEntry):
        def __init__(self):
            super().__init__()
            self.adb = Mock(spec=ADB, serial="fake-serial")
            self.ime_runtime = MobileRuntime(self.adb)
            self.observed_null = False

        def foreground_window(self, package):
            assert package == PKG
            if self.page == "home" or case in {"replaced navigation", "same window without navigation", "home had editor"}:
                return b"main"
            return b"search"

        def read_ui_tree(self):
            if self.page == "home" and case in {"replaced navigation", "home had editor"}:
                nodes = [button("发现", resource_id="a0", bounds="[5,59][96,92]")]
                if case == "home had editor":
                    nodes.append(editor(resource_id="b0", focused="false", bounds="[5,10][40,30]"))
                return tree(*nodes)
            if self.page != "input":
                return super().read_ui_tree()
            native_focus = str(already_focused or self.focused).lower()
            nodes = [editor(self.value, resource_id="a1", focused=native_focus, clickable="true",
                            bounds="[16,40][266,82]")]
            if case != "missing submit":
                nodes.append(button("搜索", resource_id="b1", bounds="[277,40][337,82]"))
            return tree(*nodes)

        def search_editor_snapshot(self, package):
            report = SERVICE
            if not self.focused or case == "persistent TYPE_NULL":
                report = report.replace("inputType=0x80001 imeOptions=0x10000003", "inputType=0x0 imeOptions=0x0")
                if self.page == "input":
                    self.observed_null = True
            self.adb.command.return_value = filtered(report)
            return self.ime_runtime.search_editor_snapshot(package)

        def tap_ui_target(self, x, y):
            assert self.page == "input" and self.held
            if not self.focused:
                assert (x, y) == (141, 61)
                self.calls.append("focus")
                self.focused = True
            else:
                assert self.value == QUERY and (x, y) == (307, 61)
                self.calls.append("submit")
                self.page = "results"

    device, planner, guard = NullEditor(), Mock(), Mock()
    planner.decide.return_value = entry_plan(tap_purpose="search_entry")

    def review(screen, candidate, context, timeout):
        binding = context["_model_binding"]
        if binding is PHONE_MODEL:
            assert (candidate.move.args.x, candidate.move.args.y) == (50, 75) and not device.calls
            return guard_verdict(False, "入口可见。")
        if binding is SEARCH_FOCUS_REVIEW:
            assert device.focused and case != "persistent TYPE_NULL"
            if case == "settles while waiting":
                assert device.calls == ["entry"]
            else:
                assert device.calls == ["entry", "focus"] or (case == "focus review denied"
                                                             and device.calls == ["entry", "focus", "review"])
            device.calls.append("review")
            return focus_review(device, focused_search=case != "focus review denied")
        assert binding is GOAL_REVIEW and device.page == "results" and device.value == QUERY
        return goal_review()

    def advance(control, seconds):
        control.check()
        if case == "settles while waiting" and device.observed_null and seconds > 0:
            device.focused = True

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, advance, 3)
    status = replay.finished.result(timeout=5)["status"]
    step = await_status(replay.chat, status)["execution"]["steps"][-1]
    if case in {"new window", "replaced navigation"}:
        assert status == "completed" and device.calls == ["entry", "focus", "review", "text", "submit"]
        assert step["status"] == "verified" and step["receipts"] == ["聚焦搜索框", "输入搜索词", "点击搜索按钮"]
    elif case == "settles while waiting":
        assert status == "completed" and device.observed_null
        assert device.calls in (["entry", "text", "submit"], ["entry", "review", "text", "submit"])
        assert step["status"] == "verified" and step["receipts"] == ["输入搜索词", "点击搜索按钮"]
    else:
        assert status == "stopped"
        if case == "persistent TYPE_NULL":
            assert device.calls == ["entry", "focus"] and step["receipts"] == ["聚焦搜索框"]
        elif case == "focus review denied":
            assert device.calls == ["entry", "focus", "review", "review"] and step["receipts"] == ["聚焦搜索框"]
        else:
            assert device.calls == ["entry"] and not step.get("receipts")
    planner.decide.assert_called_once()
    assert not device.held


@pytest.mark.parametrize("condition", [
    "opens on second tap", "stays on feed", "changed window", "replaced control", "left app", "different retry target",
    "same toolbar on new page", "only one page landmark", "changed while relocating", "changed before repeat dispatch",
    "dynamic feed before first tap", "covered after first tap",
])
def test_dashboard_entry_tap_must_open_an_editor_or_relocate_once(tmp_path, monkeypatch, condition):
    from mobile.ime import EditorBlock

    # Geometry of the discovery-page search pill, relative to the portrait
    # device image in the 18:21 capture. No recommendation content is retained.
    pill = (577, 52, 817, 87)
    feed = Image.new("RGB", (837, 1338), "white")
    ImageDraw.Draw(feed).rounded_rectangle(pill, radius=16, fill="#efefef")
    ImageDraw.Draw(feed).text((598, 62), "Search", fill="#666666")
    device, planner, guard = VisualEntry(), Mock(), Mock()
    device.search_bar_frame = lambda _: snapshot(feed)
    device.foreground_window = lambda pkg: (b"other-window" if device.page == "input" or (
        device.calls and condition == "changed window") else b"feed")
    device.search_editor_snapshot = lambda pkg: (
        ("text", None, b"editor") if device.page == "input" else ("blocked", EditorBlock.NULL_FIELD, None))
    read_tree, tap = device.read_ui_tree, device.tap
    page_changed = False

    def hierarchy():
        if device.page != "home":
            return read_tree()
        replaced = device.calls and condition == "replaced control"
        entry = button("分享" if replaced else "推荐词", resource_id="share" if replaced else "top_bar",
                       bounds="[577,52][818,88]")
        if condition == "only one page landmark":
            tab = button("首页", bounds="[5,100][105,170]")
            tab.append(view("首页", bounds="[12,112][76,149]"))
            return tree(entry, tab)
        views = [view("收藏" if page_changed else "发现"), view("首页"), entry,
                 button("收藏夹" if page_changed else "笔记", resource_id="feed_card", bounds="[25,200][260,500]")]
        if condition == "covered after first tap" and device.calls:
            views.append(view(package="com.android.systemui", resource_id="com.android.systemui:id/status_bar",
                              bounds="[0,0][837,100]"))
        return tree(*views)

    device.read_ui_tree = hierarchy
    entry_points, plans, reviews = [], [], []

    def tap_entry(x, y):
        nonlocal page_changed
        if device.page != "home":
            return tap(x, y)
        device.observe_dispatch()
        assert device.held and pill[0] <= x <= pill[2] and pill[1] <= y <= pill[3]
        entry_points.append((x, y))
        device.calls.append("entry")
        if condition == "left app":
            device.foreground = "example.other"
        if condition == "same toolbar on new page":
            page_changed = True
        if condition == "dynamic feed before first tap" or (condition == "opens on second tap" and len(entry_points) == 2):
            device.page, device.focused = "input", True

    device.tap = tap_entry

    def plan(screen, context, timeout):
        nonlocal page_changed
        assert context["_model_binding"] is SEARCH_ENTRY_MODEL
        plans.append(screen)
        if condition == "changed while relocating" and len(plans) == 2:
            page_changed = True
        if condition == "different retry target" and len(plans) > 1:
            return make_decision("tap", "打开搜索入口。", {"x": 160, "y": 250}, tap_purpose="search_entry",
                                 target_bounds=dict(left=30, top=150, right=310, bottom=370))
        # Freshly locate a different point on the same pill.
        return make_decision("tap", "打开发现页顶部的搜索栏。", {"x": 830 if len(plans) == 1 else 840, "y": 52},
                             target_bounds=dict(left=690, top=39, right=977, bottom=65), tap_purpose="search_entry")

    def review(screen, candidate, context, timeout):
        binding = context["_model_binding"]
        if binding is PHONE_MODEL:
            assert device.page == "home" and context["action_purpose"] == "search_entry"
            assert context["_reference_screen"] is plans[-1] and screen is not plans[-1]
            reviews.append(screen)
            return guard_verdict(False, "已确认发现页右上角的搜索入口。")
        if binding is GOAL_REVIEW:
            assert device.page == "results" and device.value == QUERY
            return goal_review()
        assert device.page == "input"
        return form_review(device, before_input=context["before_input"])

    def after_target():
        nonlocal page_changed
        if condition == "dynamic feed before first tap" or (condition == "changed before repeat dispatch" and len(reviews) == 2):
            page_changed = True

    planner.decide.side_effect, guard.review.side_effect = plan, review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda control, _: control.check(), 6,
                             after_target=after_target)
    result = replay.finished.result(timeout=6)
    success = condition in {"opens on second tap", "dynamic feed before first tap"}
    assert result["status"] == ("completed" if success else "stopped"), result.get("reason")
    attempts = 2 if condition in {"opens on second tap", "stays on feed"} else 1
    assert device.calls == ["entry"] * attempts + (["text", "submit"] if success else [])
    assert len(entry_points) == attempts
    if condition == "different retry target":
        assert len(plans) >= 2
    elif condition == "changed while relocating":
        assert (len(plans), len(reviews)) == (2, 1)
    elif condition == "changed before repeat dispatch":
        assert len(plans) == len(reviews) == 2
    else:
        assert len(plans) == len(reviews) == attempts
    assert len({id(screen) for screen in plans + reviews}) == len(plans) + len(reviews)
    if condition == "covered after first tap":
        assert "尚未确认进入搜索编辑页" in result["reason"]
    if attempts == 2:
        rows = await_status(replay.chat, result["status"])["execution"]["steps"]
        taps = [row for row in rows if row["action"] == "tap"]
        assert [row.get("effect") for row in taps] == ["mismatch", "matched" if success else "mismatch"]
        assert all("点击点" in row["evidence"] for row in taps)
    assert not device.held


def exercise_reported_editor(tmp_path, monkeypatch, device, review):
    planner, guard = Mock(), Mock()
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard,
                             lambda control, seconds: control.check(), 3)
    result = replay.finished.result(timeout=5)
    execution = await_status(replay.chat, result["status"])["execution"]
    planner.decide.assert_not_called()
    assert not device.held and device.adb.command.called
    assert [step["action"] for step in execution["steps"]] == ["launch_app", "search"]
    step = execution["steps"][-1]
    assert QUERY not in repr(step) and "private-hint" not in repr(step)
    return step


def test_switch_to_native_readback_preserves_the_window_bound_at_paste(tmp_path, monkeypatch):
    device = ReportedEditor(SERVICE)
    runtime = MobileRuntime(device.adb)

    def snapshot(package):
        state, detail, connection = runtime.search_editor_snapshot(package)
        return (state if device.value else "keyboard_hidden"), detail, connection

    device.search_editor_snapshot = snapshot
    device.foreground_window = lambda _: b"replacement" if device.value else b"editor"

    def review(screen, candidate, context, timeout):
        assert context["_model_binding"] is SEARCH_FOCUS_REVIEW
        return focus_review(device)

    step = exercise_reported_editor(tmp_path, monkeypatch, device, review)
    assert device.calls == ["text"] and step["status"] == "unverified"
    assert step["receipts"] == ["输入搜索词"]


@pytest.mark.parametrize(("input_type", "requires_visual"), [("0x20001", False), ("0xf1", True)],
                         ids=["multiline", "unrecognized"])
def test_reported_editor_uses_the_apps_button_after_exact_readback(tmp_path, monkeypatch, input_type, requires_visual):
    device = ReportedEditor(SERVICE.replace("0x80001", input_type))
    reviews = []

    def review(screen, candidate, context, timeout):
        if context["_model_binding"] is GOAL_REVIEW:
            assert device.calls == ["text", "submit"] and device.page == "results"
            assert screen.image().getpixel((30, 150)) == (221, 230, 236)
            reviews.append("results")
            return goal_review(reason="已看到原词的搜索结果列表。")
        check_form_phase(context)
        assert context["system_search_editor"] == "unrecognized"
        assert context["app_button_only"] is True
        assert QUERY not in repr(context) and QUERY not in repr(candidate)
        reviews.append("readback" if device.value else "focus")
        return form_review(device, keyboard_bounds=device.keyboard)

    step = exercise_reported_editor(tmp_path, monkeypatch, device, review)
    assert device.calls == ["text", "submit"] and step["status"] == "verified"
    assert step["receipts"] == ["输入搜索词", "点击搜索按钮"]
    assert reviews[-1] == "results"
    if requires_visual:
        assert reviews[0] == "focus" and reviews.count("focus") == 1
    else:
        assert reviews == ["results"]


@pytest.mark.parametrize("focused", [False, True], ids=["unconfirmed-focus", "keyboard-only"])
def test_unrecognized_editor_with_keyboard_only_cannot_submit(tmp_path, monkeypatch, focused):
    device = ReportedEditor(SERVICE.replace("0x80001", "0xf1"), app_button=False)
    reviews = []

    def review(screen, candidate, context, timeout):
        check_form_phase(context)
        assert context["system_search_editor"] == "unrecognized"
        reviews.append(device.value)
        return form_review(device, focused_search=focused, submit_kind="ime_search", submit_label="搜索键",
                           submit_bounds=device.key, keyboard_bounds=device.keyboard)

    step = exercise_reported_editor(tmp_path, monkeypatch, device, review)
    assert reviews and reviews[0] == "" and step["status"] == "unverified"
    assert device.calls == (["text"] if focused else [])
    assert step.get("receipts", []) == (["输入搜索词"] if focused else [])


def test_focused_multiline_search_field_cannot_submit_with_only_a_keyboard_key(tmp_path, monkeypatch):
    device = ReportedEditor(SERVICE.replace("0x80001", "0x20001"), app_button=False)

    def review(screen, candidate, context, timeout):
        assert context["_model_binding"] is SEARCH_FORM_REVIEW
        assert context["system_search_editor"] == "multiline"
        return form_review(device, submit_kind="ime_search", submit_label="搜索键",
                           submit_bounds=device.key, keyboard_bounds=device.keyboard)

    step = exercise_reported_editor(tmp_path, monkeypatch, device, review)
    assert step["status"] == "unverified" and device.calls == ["text"]
    assert step["receipts"] == ["输入搜索词"]


@pytest.mark.parametrize(("report", "reason"), [
    (SERVICE.replace("0x80001", "0x81"), "密码"),
    (SERVICE.replace("0x80001", "0x20051"), "消息"),
    (SERVICE.replace("0x10000003", "0x10000004"), "键盘动作"),
    ("Warning: Current input method client doesn't match the last focused window.\n" + SERVICE, "焦点窗口冲突"),
], ids=["password", "multiline-message", "send", "receiver-conflict"])
def test_reported_conflict_vetoes_even_an_explicit_app_search_button(tmp_path, monkeypatch, report, reason):
    device = ReportedEditor(report)
    review = Mock(side_effect=AssertionError("explicit system conflicts must stop before any model review"))
    step = exercise_reported_editor(tmp_path, monkeypatch, device, review)
    assert device.calls == [] and not step.get("receipts") and step["status"] == "unverified"
    assert any(reason in attempt["reason"] for attempt in step["attempts"])
    review.assert_not_called()


def test_editor_receiving_input_changes_while_unknown_field_is_reviewed(tmp_path, monkeypatch):
    device = ReportedEditor(SERVICE.replace("0x80001", "0xf1"))
    other_owner = filtered(SERVICE.replace(PKG, "private.other.receiver"))
    reviewed = []

    def review(screen, candidate, context, timeout):
        assert context["_model_binding"] is SEARCH_FOCUS_REVIEW
        reviewed.append(context["system_search_editor"])
        device.adb.command.return_value = other_owner
        return form_review(device)

    step = exercise_reported_editor(tmp_path, monkeypatch, device, review)
    assert reviewed == ["unrecognized"] and device.calls == [] and step["status"] == "unverified"
    assert not step.get("receipts") and "private.other.receiver" not in repr(step)
    assert any("其他应用" in attempt["reason"] for attempt in step["attempts"])


def test_matching_prefilled_unknown_editor_still_requires_review_before_submit(tmp_path, monkeypatch):
    device = ReportedEditor(SERVICE.replace("0x80001", "0xf1"))
    device.value = QUERY
    observed = []

    def review(screen, candidate, context, timeout):
        assert context["_model_binding"] is SEARCH_FORM_REVIEW
        observed.append(context["system_search_editor"])
        return form_review(device, focused_search=False)

    step = exercise_reported_editor(tmp_path, monkeypatch, device, review)
    assert observed and set(observed) == {"unrecognized"}
    assert device.calls == [] and not step.get("receipts") and step["status"] == "unverified"


def test_same_bounds_replacement_after_paste_retains_only_the_input_receipt(tmp_path, monkeypatch):
    device = ReportedEditor(SERVICE.replace("0x80001", "0xf1"))
    paste = device.paste
    reviews = []

    def replace_after_paste(serial, value):
        sent = paste(serial, value)
        # Same package, visible text, focus and bounds. Only the receiving field changes.
        device.field_id = "another_search_field"
        return sent

    def review(screen, candidate, context, timeout):
        binding = context["_model_binding"]
        reviews.append(binding)
        if binding is GOAL_REVIEW:
            return goal_review()
        check_form_phase(context)
        assert context["system_search_editor"] == "unrecognized"
        return form_review(device)

    device.paste = replace_after_paste
    step = exercise_reported_editor(tmp_path, monkeypatch, device, review)
    assert device.calls == ["text"] and device.value == QUERY
    assert step["status"] == "unverified" and step["receipts"] == ["输入搜索词"]
    assert reviews == [SEARCH_FOCUS_REVIEW]


def test_stop_preserves_inflight_input_receipt_after_receiver_revalidation(tmp_path, monkeypatch):
    device = ReportedEditor(SERVICE)
    original_report = iter([filtered(SERVICE)])
    unknown = filtered(SERVICE.replace("0x80001", "0xf1"))
    device.adb.command.side_effect = lambda *args: next(original_report, unknown)
    planner, guard = Mock(), Mock()
    entered, release = Event(), Event()
    paste = device.paste

    def review(screen, candidate, context, timeout):
        assert context["_model_binding"] is SEARCH_FOCUS_REVIEW and context["system_search_editor"] == "unrecognized"
        return form_review(device)

    def paste_and_wait_for_receipt(serial, value):
        sent = paste(serial, value)
        entered.set()
        assert release.wait(5)
        return sent

    device.paste = paste_and_wait_for_receipt
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda control, _: control.check(), 3)
    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            assert entered.wait(5)
            stopped = worker.submit(replay.chat.stop, {"turn_id": replay.turn, "expected_serial": device.adb.serial})
            await_status(replay.chat, "stopping")
        finally:
            release.set()
        stopped.result(timeout=5)
    assert replay.finished.result(timeout=5)["status"] == "stopped"
    assert device.calls == ["text"] and not device.held
    step = await_status(replay.chat, "stopped")["execution"]["steps"][-1]
    assert step.get("receipts") == ["输入搜索词"] and step["status"] == "executed"
    assert [(s["status"], s["observation"]) for s in replay.bound_steps] == [("executing", "输入搜索词")]
    planner.decide.assert_not_called()
    guard.review.assert_called_once()


@pytest.mark.parametrize("case", ["confirmed hint", "existing text", "receiver changed", "cancel recheck"])
def test_multiline_contents_change_after_the_input_step_begins(tmp_path, monkeypatch, case):
    device = ReportedEditor(SERVICE.replace("0x80001", "0x20001"))
    device.field_id = "entry_field"
    planner, guard = Mock(), Mock()
    reviews = []
    dispatch_began, rechecking, release = Event(), Event(), Event()
    showing_hint = True
    private_text = "private-field-value"
    static_hint = "private-static-hint"

    def native_field():
        flag = False if device.value else showing_hint
        metadata = {} if flag is None else {"showing_hint_text": str(flag).lower()}
        text = device.value or (private_text if dispatch_began.is_set() else "initial suggestion")
        return editor(text, hint=static_hint, resource_id=f"{PKG}:id/{device.field_id}",
                      bounds="[16,40][266,82]", **metadata)

    def change_when_executing(step):
        nonlocal showing_hint
        if step["status"] == "executing" and step.get("observation") == "输入搜索词" and not dispatch_began.is_set():
            dispatch_began.set()
            showing_hint = False if case == "existing text" else None
            if case == "receiver changed":
                device.field_id = "replacement_field"

    def review(screen, candidate, context, timeout):
        nonlocal showing_hint
        if context["_model_binding"] is GOAL_REVIEW:
            reviews.append("results")
            return goal_review()
        check_form_phase(context)
        assert context["system_search_editor"] == "multiline"
        assert all(word not in repr((context, candidate)) for word in (QUERY, private_text, static_hint))
        if context.get("recheck_contents") is True:
            assert dispatch_began.is_set() and device.calls == []
            reviews.append("recheck")
            if case == "cancel recheck":
                rechecking.set()
                assert release.wait(5)
            showing_hint = True
        else:
            reviews.append("readback" if device.value else "focus")
        return form_review(device)

    device.native_field = native_field
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda control, _: control.check(),
                             3, after_step=change_when_executing)
    if case == "cancel recheck":
        try:
            assert rechecking.wait(5)
            replay.chat.stop({"turn_id": replay.turn, "expected_serial": device.adb.serial})
        finally:
            release.set()
    result = replay.finished.result(timeout=5)
    success = case == "confirmed hint"
    assert result["status"] == ("completed" if success else "stopped")
    step = await_status(replay.chat, result["status"])["execution"]["steps"][-1]
    expected_reviews = {
        "confirmed hint": ["focus", "recheck", "results"],
        "existing text": ["focus"],
        "receiver changed": ["focus"],
        "cancel recheck": ["focus", "recheck"],
    }
    assert dispatch_began.is_set() and reviews == expected_reviews[case]
    assert step["status"] == {"confirmed hint": "verified", "cancel recheck": "interrupted"}.get(case, "unverified")
    assert device.calls == (["text", "submit"] if success else []) and not device.held
    assert step.get("receipts", []) == (["输入搜索词", "点击搜索按钮"] if success else [])
    assert (device.value == QUERY) is success
    assert all(word not in repr(step) for word in (QUERY, private_text, static_hint))
    planner.decide.assert_not_called()
