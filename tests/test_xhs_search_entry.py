import json
from unittest.mock import Mock

from PIL import Image, ImageDraw
import pytest

from phone_agent.search_controls import find_native_entry
from test_phone_chat_runtime import guard_verdict, make_decision
from test_phone_search_acceptance import start_dashboard
from test_phone_search_dec4 import DecemberSearchPhone, MULTILINE, PACKAGE
from test_phone_search_frames import snapshot
from test_phone_ui_tree import button, tree, view
from test_phone_verification import goal_review


def toolbar(top, *, second=False, icon=True):
    image = Image.new("RGB", (760, 476), "white")
    draw = ImageDraw.Draw(image)
    for y in ([top, top + 40] if second else [top]):
        draw.rounded_rectangle((490, y, 741, y + 32), radius=16, fill="#f5f5f5")
        if icon:
            draw.ellipse((503, y + 6, 518, y + 21), outline="#999999", width=2)
            draw.line((515, y + 18, 522, y + 25), fill="#999999", width=3)
    return snapshot(image)


def native_bar(bounds):
    entry = button("", package=PACKAGE, resource_id="", bounds=bounds)
    entry.append(view("搜索", package=PACKAGE, bounds=bounds))
    return tree(entry, view("发现", package=PACKAGE), view("关注", package=PACKAGE))


@pytest.mark.parametrize("case", ["native moves", "native appears", "visual", "icon expands to pill", "page stays on feed"])
def test_entry_uses_final_native_or_visual_target(tmp_path, monkeypatch, case):
    phone = DecemberSearchPhone(MULTILINE, focus_known=True, starts_on_feed=True)
    read_form, form_image, form_tap = phone.read_ui_tree, phone.screenshot, phone.tap_ui_target
    form_pixel_tap = phone.tap
    planner, reviewer = Mock(), Mock()
    taps, feed_images = [], []
    dispatched_native = False

    def read_tree():
        if phone.page != "home":
            return read_form()
        if case == "native moves":
            return native_bar("[350,90][660,139]" if dispatched_native else "[490,50][742,83]")
        if case == "native appears" and planner.decide.called:
            return native_bar("[350,90][660,139]")
        if case == "icon expands to pill":
            bounds = "[490,44][742,83]" if planner.decide.called else "[680,44][742,83]"
            return tree(button("", package=PACKAGE, resource_id="", bounds=bounds), view("发现", package=PACKAGE))
        return tree(button("关注", package=PACKAGE))

    def screenshot():
        if phone.page != "home":
            return form_image()
        frame = toolbar(50 if feed_images else 44)
        feed_images.append(frame)
        return frame

    def tap(x, y, native):
        if phone.page != "home":
            return (form_tap if native else form_pixel_tap)(x, y)
        taps.append((x, y, native))
        phone.calls.append("entry")
        if case != "page stays on feed":
            phone.page = "input"

    def before_send(step):
        nonlocal dispatched_native
        if step["status"] == "executing" and step.get("operation") == "打开搜索入口":
            dispatched_native = True

    phone.read_ui_tree, phone.screenshot = read_tree, screenshot
    phone.tap_ui_target = lambda x, y: tap(x, y, True)
    phone.tap = lambda x, y: tap(x, y, False)
    if case == "icon expands to pill":
        planner.decide.return_value = make_decision("tap", "点击右上角搜索图标", {"x": 935, "y": 135},
                                                  tap_purpose="search_entry",
                                                  target_bounds=dict(left=895, top=92, right=976, bottom=174))
    else:
        planner.decide.return_value = make_decision("tap", "定位入口", {"x": 800, "y": 135}, tap_purpose="search_entry",
                                                  target_bounds=dict(left=630, top=90, right=975, bottom=175))
    def review(*args):
        if phone.page == "results":
            return goal_review()
        pytest.fail("搜索入口点击不应额外调用复核模型")

    reviewer.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, phone, planner, reviewer, lambda ctrl, _: ctrl.check(), 5,
                             prepare_search_replacement=phone.prepare_replacement, after_step=before_send)
    result = replay.finished.result(timeout=6)
    logfile, = (tmp_path / "logs" / "phone-search").glob("*.jsonl")
    rows = [json.loads(line) for line in logfile.read_text().splitlines()]
    initial, = (r for r in rows if r["stage"] == "SEARCH_ENTRY_CANDIDATES")
    row, = (r for r in rows if r["stage"] == "SEARCH_ENTRY")
    assert initial["android_candidates"]
    assert planner.decide.call_count == (0 if case == "native moves" else 1)
    if case == "page stays on feed":
        assert result["status"] == "stopped" and "未能确认进入搜索编辑页" in result["reason"]
        assert len(taps) == 1 and phone.calls == ["entry"]
        reviewer.review.assert_not_called()
    else:
        assert result["status"] == "completed", result
        x, y, native = taps[0]
        assert len(taps) == 1 and row["dispatch_point"] == [x, y]
        if case in {"visual", "icon expands to pill"}:
            assert not native and len(feed_images) == 1
            assert row["source"] == "visual_search_entry"
            if case == "icon expands to pill":
                assert 490 <= x <= 742 and 44 <= y <= 83
        else:
            assert native and (x, y) == (505, 114) and row["android_selection"] == "selected"
            assert len(feed_images) == (0 if case == "native moves" else 1)
            assert row["android_entry_rect"] == [350, 90, 659, 138]


def test_ambiguous_and_disabled_android_candidates_are_logged():
    entries = [button("进入搜索", package=PACKAGE, bounds=f"[{x},10][{x + 90},40]", enabled=enabled)
               for x, enabled in ((10, "true"), (110, "true"), (210, "false"))]
    evidence = {}
    assert find_native_entry(tree(*entries), evidence) is None
    assert evidence["android_selection"] == "ambiguous"
    assert sorted(row["reason"] for row in evidence["android_candidates"]) == [
        "ambiguous", "ambiguous", "not_enabled_clickable_entry"]


@pytest.mark.parametrize(
    ("overrides", "expected_reason", "expected_error", "expected_message"),
    [
        ({"confidence": 0.85}, "policy_low_confidence", "LowConfidence",
         "模型对这一步把握不足（置信度 0.85，低于要求 0.90），已停止操作。"),
        ({"risks": ["unclear_entry"]}, "policy_planner_risk", "SafetyViolation",
         "模型判断这一步存在风险（unclear_entry），已停止操作。"),
        ({"target": "   "}, "policy_missing_target", "SafetyViolation",
         "模型未说明这一步要操作的目标控件，已停止操作。"),
    ],
)
def test_entry_policy_rejection_is_logged_with_reason(
    tmp_path, monkeypatch, overrides, expected_reason, expected_error, expected_message
):
    phone = DecemberSearchPhone(MULTILINE, focus_known=True, starts_on_feed=True)
    phone.read_ui_tree = lambda: tree(button("关注", package=PACKAGE))
    phone.screenshot = lambda: toolbar(44)
    planner, reviewer = Mock(), Mock()
    base = make_decision(
        "tap",
        "点击顶部搜索栏",
        {"x": 800, "y": 90},
        tap_purpose="search_entry",
        target_bounds=dict(left=630, top=36, right=975, bottom=164),
    )
    payload = json.loads(base.raw)
    payload.update(confidence=0.96, risks=[], target="顶部搜索栏")
    payload.update(overrides)
    planner.decide.return_value = type(base)(json.dumps(payload), base.latency_ms, base.usage, base.coordinate_space)
    reviewer.review.side_effect = lambda *args: pytest.fail("策略拦截不应调用复核模型")
    replay = start_dashboard(tmp_path, monkeypatch, phone, planner, reviewer, lambda ctrl, _: ctrl.check(), 5,
                             prepare_search_replacement=phone.prepare_replacement)
    result = replay.finished.result(timeout=6)
    assert result["status"] == "failed"
    assert result["reason"] == expected_message

    logfile, = (tmp_path / "logs" / "phone-search").glob("*.jsonl")
    rows = [json.loads(line) for line in logfile.read_text().splitlines()]
    row, = (r for r in rows if r["stage"] == "SEARCH_ENTRY")
    assert row["review_outcome"] == "rejected"
    assert row["failure_reason"] == expected_reason
    assert row["policy_error"] == expected_error
    assert row["action"] == "tap"
    assert row["confidence"] == overrides.get("confidence", 0.96)
    assert row["min_confidence"] == 0.9
    assert row["has_target"] is (expected_reason != "policy_missing_target")
    assert row["risks"] == overrides.get("risks", [])
    assert row["reported_space"] == "normalized_1000" and row["reported_point"] == [800, 90]
    assert row["vision_entry_rect"]
    assert "dispatch_point" not in row
