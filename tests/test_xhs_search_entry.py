import json
from unittest.mock import Mock

from PIL import Image, ImageDraw
import pytest

from phone_agent.search import _xhs_native_entry
from test_phone_chat_runtime import make_decision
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


@pytest.mark.parametrize("case", ["native moves", "native appears", "native after measurement", "visual", "white margin",
                                  "two bars", "no icon", "page stays on feed"])
def test_entry_uses_final_native_or_measured_center(tmp_path, monkeypatch, case):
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
        if ((case == "native appears" and planner.decide.called)
                or (case == "native after measurement" and len(feed_images) == 2)):
            return native_bar("[350,90][660,139]")
        return tree(button("关注", package=PACKAGE))

    def screenshot():
        if phone.page != "home":
            return form_image()
        if feed_images and case == "white margin":
            frame = snapshot(Image.new("RGB", (760, 476), "white"))
        else:
            frame = toolbar(50 if feed_images else 44, second=case == "two bars", icon=case != "no icon")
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
        if step["status"] == "executing" and step.get("observation") == "打开搜索入口":
            dispatched_native = True

    phone.read_ui_tree, phone.screenshot = read_tree, screenshot
    phone.tap_ui_target = lambda x, y: tap(x, y, True)
    phone.tap = lambda x, y: tap(x, y, False)
    # The suggested point is above the visible pill. The crop includes both edges.
    planner.decide.return_value = make_decision("tap", "定位入口", {"x": 800, "y": 90}, tap_purpose="search_entry",
                                              target_bounds=dict(left=630, top=36, right=975, bottom=164))
    reviewer.review.side_effect = lambda *args: goal_review() if phone.page == "results" else pytest.fail("入口调用了复核模型")
    replay = start_dashboard(tmp_path, monkeypatch, phone, planner, reviewer, lambda ctrl, _: ctrl.check(), 5,
                             prepare_search_replacement=phone.prepare_replacement, after_step=before_send)
    result = replay.finished.result(timeout=6)
    logfile, = (tmp_path / "logs" / "phone-search").glob("*.jsonl")
    rows = [json.loads(line) for line in logfile.read_text().splitlines()]
    initial, = (r for r in rows if r["stage"] == "SEARCH_ENTRY_CANDIDATES")
    row, = (r for r in rows if r["stage"] == "SEARCH_ENTRY")
    assert initial["android_candidates"]
    assert planner.decide.call_count == (0 if case == "native moves" else 1)
    if case != "native moves":
        assert row["reported_space"] == "normalized_1000" and row["reported_point"] == [800, 90]
    if case == "page stays on feed":
        assert result["status"] == "stopped" and "未能确认进入搜索编辑页" in result["reason"]
        assert len(taps) == 1 and phone.calls == ["entry"]
        reviewer.review.assert_not_called()
    elif case in {"white margin", "two bars", "no icon"}:
        assert result["status"] == "stopped" and not taps
        assert row["review_outcome"] == "rejected" and "dispatch_point" not in row
        reviewer.review.assert_not_called()
    else:
        assert result["status"] == "completed", result
        x, y, native = taps[0]
        assert len(taps) == 1 and row["dispatch_point"] == [x, y]
        if case == "visual":
            assert not native and 613 <= x <= 617 and y == 66
            assert row["local_entry_rect"] and row["android_candidates"][0]["reason"] == "no_search_identity"
        else:
            assert native and (x, y) == (505, 114) and row["android_selection"] == "selected"
            assert len(feed_images) == {"native moves": 0, "native appears": 1, "native after measurement": 2}[case]
            assert row["android_entry_rect"] == [350, 90, 659, 138]
            if case == "native after measurement":
                assert row["local_entry_rect"] and row["android_before_local"]["selection"] == "no_eligible_candidate"


def test_ambiguous_and_disabled_android_candidates_are_logged():
    entries = [button("进入搜索", package=PACKAGE, bounds=f"[{x},10][{x + 90},40]", enabled=enabled)
               for x, enabled in ((10, "true"), (110, "true"), (210, "false"))]
    evidence = {}
    assert _xhs_native_entry(tree(*entries), evidence) is None
    assert evidence["android_selection"] == "ambiguous"
    assert sorted(row["reason"] for row in evidence["android_candidates"]) == [
        "ambiguous", "ambiguous", "not_enabled_clickable_entry"]
