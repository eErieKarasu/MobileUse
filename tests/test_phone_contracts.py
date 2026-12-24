"""Unit tests for Stage 1 core contracts: EventBus, TraceRecorder, ScreenState, SkillContext."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image

from core.schemas import TargetBounds
from phone_agent.control import ChatControl
from phone_agent.events import (
    ActionDispatchedEvent,
    EventBus,
    GeometryEvent,
    ReadbackEvent,
    StepEvent,
    TargetMarkedEvent,
    TraceRecorder,
)
from phone_agent.search_controls import find_native_entry
from phone_agent.screen_state import ScreenState
from phone_agent.skill import SkillContext, SkillResult
from phone_agent.steps import TurnSteps, dispatch_input
from test_phone_search_frames import snapshot
from test_phone_ui_tree import PKG, button, editor, tree


def test_event_bus_routes_typed_and_wildcard_subscribers_and_unsubscribes():
    bus = EventBus()
    typed_events, all_events = [], []
    unsub = bus.subscribe(typed_events.append, StepEvent)
    bus.subscribe(all_events.append)

    step = StepEvent(step={"number": 1, "action": "tap", "title": "t", "status": "reviewing"})
    readback = ReadbackEvent(record={"stage": "POST_PASTE_READBACK"})
    bus.emit(step)
    bus.emit(readback)
    unsub()
    bus.emit(step)

    assert typed_events == [step]
    assert all_events == [step, readback, step]


def test_trace_recorder_isolates_logs_and_forwards_ui_callbacks(tmp_path):
    bus = EventBus()
    steps_seen, targets_seen = [], []
    recorder = TraceRecorder(on_step=steps_seen.append, on_target=lambda *a, **kw: targets_seen.append((a, kw)), logs_root=tmp_path)
    recorder.attach(bus)

    screen = snapshot(Image.new("RGB", (200, 100), "white"))
    bus.emit(StepEvent(step={"number": 1, "action": "search", "title": "搜索", "status": "reviewing"}))
    bus.emit(TargetMarkedEvent(screen=screen, x=10, y=20, bounds=TargetBounds(left=5, top=15, right=15, bottom=25), serial="s1"))
    bus.emit(GeometryEvent(measurements={"stage": "PRE_PASTE_VERIFICATION", "vision_rect_kind": "editor", "vision_editor_rect": [10, 10, 50, 40]},
                           screen=screen, model_input=screen))
    bus.emit(ReadbackEvent(record={"stage": "POST_PASTE_READBACK", "text": "secret"}))

    assert len(steps_seen) == 1
    assert len(targets_seen) == 1 and targets_seen[0][1] == {"serial": "s1"}
    assert recorder.last_logged_geometry is not None
    assert "frame_id" in recorder.last_logged_geometry
    assert list((tmp_path / "phone-search").glob("*.jsonl"))
    assert list((tmp_path / "phone-search" / "readback").glob("*.jsonl"))


def test_screen_state_caches_and_invalidates_lazy_reads():
    calls = {"fg": 0, "win": 0, "tree": 0, "shot": 0}
    screen = snapshot(Image.new("RGB", (100, 100), "white"))

    def fg():
        calls["fg"] += 1
        return PKG

    def win(pkg):
        calls["win"] += 1
        return b"w1"

    def read_tree():
        calls["tree"] += 1
        return tree(editor(""))

    def shot():
        calls["shot"] += 1
        return screen

    device = SimpleNamespace(foreground_package=fg, foreground_window=win, read_ui_tree=read_tree, screenshot=shot)
    state = ScreenState(device, lambda: 10.0, package=PKG)

    assert state.foreground_package() == PKG
    assert state.foreground_package() == PKG
    assert state.foreground_window() == b"w1"
    assert state.foreground_window() == b"w1"
    assert state.ui_tree()[0] is not None
    assert state.ui_tree()[0] is not None
    assert state.screenshot() is screen
    assert state.screenshot() is screen
    assert calls == {"fg": 3, "win": 1, "tree": 1, "shot": 1}

    state.invalidate()
    assert state.foreground_package() == PKG
    assert calls["fg"] == 4


def test_skill_context_dispatch_and_mark_target_emit_events():
    bus = EventBus()
    dispatched_events, marked_events = [], []
    bus.subscribe(dispatched_events.append, ActionDispatchedEvent)
    bus.subscribe(marked_events.append, TargetMarkedEvent)

    steps = TurnSteps(None, event_bus=bus)
    steps.begin(1, "tap", "点击")
    control = ChatControl()
    ctx = SkillContext(
        device=SimpleNamespace(),
        model=None,
        guard=None,
        limits=SimpleNamespace(),
        control=control,
        changes=None,
        events=bus,
        steps=steps,
        chat=SimpleNamespace(),
        context={},
        serial="dev-1",
        remaining=lambda: 10.0,
        capture=lambda: None,
    )
    ok = ctx.dispatch(lambda: None, move={"action": "tap", "args": {"x": 1, "y": 2}}, target="按钮", expected="变化")
    assert ok is True
    assert len(dispatched_events) == 1
    ctx.mark_target("img", 1, 2)
    assert len(marked_events) == 1 and marked_events[0].serial == "dev-1"
    res = SkillResult(status="success", reason="done")
    assert res.status == "success"


def test_search_entry_is_selected_by_control_identity_across_packages():
    for package in ("com.xingin.xhs", "org.example.reader", "net.example.new_app"):
        evidence = {}
        ui = tree(button("搜索", package=package, resource_id=f"{package}:id/home_search_icon"))
        assert find_native_entry(ui, evidence) == ui.nodes[0]
        assert evidence["android_selection"] == "selected"
