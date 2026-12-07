"""Search-entry coordinates from the Dec 4 incident, with explicit synthetic window geometry."""
from dataclasses import replace
import subprocess
from unittest.mock import Mock
from xml.etree import ElementTree as ET

from PIL import Image
import pytest

from mobile.adb import ADB
from mobile.desktop import _BAR_FILTER
from mobile.device import MobileRuntime
from phone_agent.decisions import PHONE_MODEL
from phone_agent.search import SearchEntryConflict, search_entry_source
from phone_agent.verification import GOAL_REVIEW
from test_mobile_ime_search import DUMP_WINDOWS
from test_phone_chat_runtime import guard_verdict, make_decision
from test_phone_search import SearchDevice, execute as execute_search
from test_phone_search_acceptance import VisualEntry, focus_review, snapshot, start_dashboard
from test_phone_search_recovery import form_review
from test_phone_ui_tree import PKG, tree, view
from test_phone_verification import goal_review


BAD_POINT = (1271, 55)
APP_POINT = (1271, 170)


def native_observer(insets="", *, window=None, app_bounds="[0,0][1904,3040]"):
    adb = Mock(spec=ADB)
    root = ET.Element("displays")
    display = ET.SubElement(root, "display", id="0")
    owner = ET.SubElement(display, "window", type="TYPE_APPLICATION", layer="2", focused="true", bounds=app_bounds)
    ET.SubElement(owner, "hierarchy").append(view("发现", package=PKG))
    if window:
        kind, bounds, layer = window
        ET.SubElement(display, "window", type=kind, layer=str(layer), bounds=bounds, focused="false")
    def command(*args):
        if args == DUMP_WINDOWS:
            return ET.tostring(root)
        assert args == ("exec-out", "dumpsys window displays | sed -nE '" + _BAR_FILTER + "'")
        return subprocess.run(["sed", "-nE", _BAR_FILTER], input=insets.encode(), capture_output=True, check=True).stdout

    adb.command.side_effect = command
    return MobileRuntime(adb).search_entry_obstruction


@pytest.mark.parametrize("kind", ["type=ITYPE_STATUS_BAR", "id=cafe0000 type=statusBars"])
def test_visible_system_insets_in_edge_to_edge_window(kind):
    raw = (f"Display: mDisplayId=0\n WindowInsetsStateController\n  InsetsState\n"
           f"   InsetsSource {kind} frame=[0,0][1904,100] visible=true flags=\n  Control map:\n")
    observe = native_observer(raw)
    data = observe(PKG, (BAD_POINT,))
    assert data["source"] == "window_insets" and data["point"] == list(BAD_POINT)
    assert data["bounds"] == [0, 0, 1904, 100]
    assert observe(PKG, ((1271, 100),)) is None  # The lower edge is exclusive.
    assert native_observer(raw.replace("visible=true", "visible=false"))(PKG, (BAD_POINT,)) is None
    assert native_observer(raw.replace("visible=true", "visibleFrame=[0,0][1904,50] visible=true"))(PKG, (BAD_POINT,)) is None
    assert native_observer(raw.replace("visible=true", "visibleFrmae=[0,0][1904,50] visible=true"))(PKG, (BAD_POINT,)) is None
    assert native_observer("Display: mDisplayId=0\n" + raw.replace("mDisplayId=0", "mDisplayId=1"))(PKG, (BAD_POINT,)) is None


def test_only_display_controller_insets_can_block_a_click():
    cached_bar = "    InsetsSource id=cafe0000 type=statusBars frame=[0,0][1904,100] visible=true\n"
    header = "Display: mDisplayId=0\n WindowInsetsStateController\n  InsetsState\n"
    raw = header + cached_bar.replace("visible=true", "visible=false") + "  InsetsSourceProviders:\n" + cached_bar
    assert native_observer(raw)(PKG, (BAD_POINT,)) is None
    assert native_observer("Display: mDisplayId=0\n" + cached_bar)(PKG, (BAD_POINT,)) is None
    assert native_observer("WindowInsetsStateController\n  InsetsState\n" + cached_bar)(PKG, (BAD_POINT,)) is None


@pytest.mark.parametrize("source", ["accessibility windows", "ui tree"])
def test_named_android_entry_rechecks_its_exposure_at_dispatch(source):
    phone = SearchDevice(page="home")
    started = False
    def step(row):
        nonlocal started
        if row["status"] == "executing":
            started = True
    if source == "accessibility windows":
        check = native_observer(window=("TYPE_SYSTEM", "[0,0][150,100]", 4))
        def obstruction(package, points):
            assert started and points == ((55, 40),)
            return check(package, points)
        phone.search_entry_obstruction = obstruction
    else:
        read = phone.read_ui_tree
        phone.read_ui_tree = lambda: replace(read(), system_bar_bounds=((0, 0, 150, 100),)) if started else read()
    outcome = execute_search(phone, on_step=step)
    assert started and not outcome.dispatched and not phone.calls
    assert "(55, 40)" in outcome.evidence


@pytest.mark.parametrize("window,app_bounds,reason", [
    (("TYPE_STATUS_BAR", "[0,0][1904,104]", 3), "[0,0][1904,3040]", "system_bar"),
    (("TYPE_SYSTEM", "[1100,0][1500,100]", 3), "[0,0][1904,3040]", "covered_by_window"),
    (None, "[900,78][1904,1700]", "outside_app_window"),
    (("TYPE_APPLICATION", "[0,0][1904,104]", 1), "[0,0][1904,3040]", None),
    (None, "[0,0][1904,3040]", None),
])
def test_entry_window_exposure_without_a_focused_editor(window, app_bounds, reason):
    observe = native_observer(window=window, app_bounds=app_bounds)
    rejection = observe(PKG, (APP_POINT, BAD_POINT))
    assert (rejection["failure_reason"] if rejection else None) == reason
    assert observe(PKG, (APP_POINT,)) is None


def test_mixed_tree_can_identify_a_system_bar_even_without_an_entry_adapter():
    phone = VisualEntry()
    phone.read_ui_tree = lambda: tree(view(package=PKG), view(package="com.android.systemui",
                              resource_id="com.android.systemui:id/status_bar", bounds="[0,0][1904,102]"))
    with pytest.raises(SearchEntryConflict) as caught:
        search_entry_source(phone, PKG, BAD_POINT, None, lambda: 20)
    assert caught.value.evidence["bounds"] == [0, 0, 1903, 101]
    assert search_entry_source(phone, PKG, APP_POINT, None, lambda: 20).point == APP_POINT


@pytest.mark.parametrize("bar_appears_after_review", [False, True])
def test_bad_entry_replans_before_dispatch_then_searches(tmp_path, monkeypatch, bar_appears_after_review):
    phone = VisualEntry()
    planner, guard = Mock(), Mock()
    phone.search_bar_frame = lambda _: snapshot(Image.new("RGB", (1904, 3040), "white"))
    check = native_observer(window=("TYPE_STATUS_BAR", "[0,0][1904,100]", 4))
    phone.search_entry_obstruction = lambda pkg, pts: check(pkg, pts) if guard.review.called or not bar_appears_after_review else None
    def candidate(y, bounds):
        reply = make_decision("tap", "打开搜索入口。", {"x": 1271, "y": y}, tap_purpose="search_entry",
                              target_bounds=dict(zip(("left", "top", "right", "bottom"), bounds)))
        return replace(reply, coordinate_space="original_pixel")
    planner.decide.side_effect = [candidate(55, [685, 36, 1861, 76]), candidate(170, [685, 118, 1861, 238])]
    reviewed_points, taps = [], []
    original_tap = phone.tap
    def tap(x, y):
        if phone.page == "home":
            taps.append((x, y))
            phone.focused = True
        original_tap(x, y)
    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is PHONE_MODEL:
            reviewed_points.append((candidate.move.args.x, candidate.move.args.y))
            return guard_verdict(False, "搜索入口在当前应用。")
        if request["_model_binding"] is GOAL_REVIEW:
            return goal_review()
        return focus_review(phone) if request["before_input"] else form_review(phone)
    phone.tap = tap
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, phone, planner, guard, lambda c, _: c.check(), 6)
    result = replay.finished.result(timeout=8)
    assert result["status"] == "completed", result
    assert taps == [APP_POINT] and phone.calls == ["entry", "text", "submit"]
    assert reviewed_points == ([BAD_POINT] if bar_appears_after_review else []) + [APP_POINT]
