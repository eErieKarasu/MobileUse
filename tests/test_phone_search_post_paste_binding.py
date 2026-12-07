"""Offline replay of an Android search form redrawing into autocomplete after a paste."""
from contextlib import nullcontext
from dataclasses import replace
import json
from unittest.mock import Mock

import pytest
from PIL import Image, ImageDraw

from models.base import ModelError
from perception.observation import FrameInfo
from perception.text import TextResult, TextSpan
from perception.types import Box
from phone_agent.search_ocr import SearchTextReader
from phone_agent.verification import GOAL_REVIEW
from test_dashboard_chat import await_status
from test_phone_search_acceptance import start_dashboard
from test_phone_search_dec4 import PACKAGE
from test_phone_search_frames import snapshot
from test_phone_search_recovery import QUERY
from test_phone_search_suggestions import SuggestionPhone
from test_phone_ui_tree import button, editor, tree, view
from test_phone_verification import goal_review


@pytest.mark.parametrize("change", [
    "clear icon appears", "row gains a sibling before the field", "lost focus", "different row",
    "only editor index changes", "editor changes parent", "new resource ID",
    "different connection", "different window", "no window", "no connection", "rotated",
    "different text", "showing hint", "second editor", "button changes before tap", "hint changes before tap",
])
def test_post_paste_autocomplete_keeps_the_bound_editor(tmp_path, monkeypatch, change):
    device = SuggestionPhone()
    app_tree = device.read_ui_tree
    read_editor = device.search_receiver_snapshot
    before_tap = False

    def receiver_snapshot(package):
        state, issue, connection = read_editor(package)
        if change == "no connection":
            connection = None
        elif change == "different connection" and "text" in device.calls:
            connection = b"replacement connection"
        return state, issue, connection

    def window(package):
        assert package == PACKAGE
        if change == "no window":
            return None
        return b"replacement window" if change == "different window" and "text" in device.calls else b"search window"

    def read_tree():
        if "text" not in device.calls or device.page != "input":
            return app_tree()
        # The populated page shows a clear icon and query suggestions in place of the history headings.
        row = view(package=PACKAGE, **{"class": "android.widget.LinearLayout"}, bounds="[10,35][348,92]")
        if change == "row gains a sibling before the field":
            row.append(view(package=PACKAGE, bounds="[11,40][15,82]"))
        value = QUERY + "女" if change == "different text" else device.value
        device.read_values.append(value)
        field = editor(value, hint="请输入关键词" if before_tap and change == "hint changes before tap" else "",
                       package=PACKAGE, resource_id="other" if change == "new resource ID" else "",
                       focused=str(change != "lost focus").lower(), editable="true",
                       showing_hint_text=str(change == "showing hint").lower(),
                       bounds="[16,90][235,132]" if change == "different row" else "[16,40][235,82]")
        if change == "only editor index changes":
            row.append(view(package=PACKAGE, bounds="[11,40][15,82]"))
        elif change == "editor changes parent":
            wrapper = view(package=PACKAGE, **{"class": "android.widget.FrameLayout"}, bounds=field.get("bounds"))
            wrapper.append(field)
            row.append(wrapper)
        else:
            row.append(field)
        row.append(button("取消" if before_tap and change == "button changes before tap" else "搜索",
                          package=PACKAGE, bounds="[277,40][337,82]"))
        if change == "only editor index changes":
            row.append(field)
        row.append(button("清除搜索词", package=PACKAGE, resource_id=f"{PACKAGE}:id/clear_query",
                          bounds="[236,40][266,82]"))
        children = [row, view(QUERY + "男", package=PACKAGE, bounds="[12,103][157,135]")]
        if change == "second editor":
            children.append(editor(QUERY, package=PACKAGE, focused="false", bounds="[16,180][235,222]"))
        return replace(tree(*children), display_rotation=1 if change == "rotated" else 0)

    def on_step(step):
        nonlocal before_tap
        if step["status"] == "executing" and step.get("observation") == "点击搜索按钮":
            before_tap = True

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results" and device.value == QUERY
            return goal_review()
        raise ModelError("No additional visual evidence in this replay.")

    device.search_receiver_snapshot = receiver_snapshot
    device.foreground_window = window
    device.read_ui_tree = read_tree
    guard = Mock()
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, Mock(), guard, lambda c, _: c.check(), 3,
                             prepare_search_replacement=device.prepare_replacement, after_step=on_step)
    result = replay.finished.result(timeout=6)
    completed = change in {"clear icon appears", "row gains a sibling before the field", "hint changes before tap",
                           "only editor index changes", "editor changes parent", "no connection", "no window", "new resource ID"}
    status = "completed" if completed else "stopped"
    assert result["status"] == status, result
    assert device.calls == ["select all", "text"] + (["submit"] if completed else [])
    steps = await_status(replay.chat, status)["execution"]["steps"]
    receipts = [receipt for step in steps for receipt in step.get("receipts", [])]
    assert receipts == ["全选并粘贴搜索词"] + (["点击搜索按钮"] if completed else [])
    if completed:
        guard.review.assert_called_once()
    if completed or change == "button changes before tap":
        assert before_tap


@pytest.mark.parametrize(("native_text", "optical_readback"), [
    ("labelled", "exact"), ("hidden", "exact"), ("labelled", "different"), ("hidden", "unreadable"),
    ("labelled", "changes before tap"), ("hidden", "changes before tap"), ("hidden", "caret"), ("missing", "unreadable"),
])
def test_resized_native_editor_needs_exact_ocr_when_it_cannot_report_the_literal_query(
        tmp_path, monkeypatch, native_text, optical_readback):
    device = SuggestionPhone()
    app_tree, app_screen = device.read_ui_tree, device.screenshot
    reads = []
    now = 0.
    native_reads = []
    signal = Mock()
    def wait_for_hint(seconds):
        nonlocal now
        now += seconds
        return signal.wait.call_count <= 3

    monkeypatch.setattr("phone_agent.changes.monotonic", lambda: now)
    signal.wait.side_effect = wait_for_hint
    device.watch_ui_events = lambda: nullcontext(signal)
    before_tap = False
    field_box = (16, 40, 235, 82)
    raw_text, raw_hint, reason = {
        "labelled": ("搜索, " + QUERY, ' 提示："搜索"\n', "labelled_text"),
        "hidden": ("", None, "empty_text"),
        "missing": (None, "", "missing_text"),
    }[native_text]
    # Distinct glyph strips give the offline reader an independent observation of the cropped field.
    strips = {}
    for text, glyphs in [(QUERY, "beach outfit"), (QUERY + "女", "beach outfit +"), (QUERY + "|", "beach outfit |")]:
        strip = Image.new("RGB", (219, 42), "white")
        ImageDraw.Draw(strip).text((7, 9), glyphs, fill="black")
        strips[text] = strip

    def read_tree():
        if device.page != "input" or "text" not in device.calls:
            return app_tree()
        native_reads.append(now)
        row = view(package=PACKAGE, **{"class": "android.widget.LinearLayout"}, bounds="[10,35][348,92]")
        field = editor(raw_text or "", package=PACKAGE, resource_id="", showing_hint_text="false", editable="true",
                       bounds="[16,40][235,82]")
        if raw_text is None:
            del field.attrib["text"]
        if raw_hint is not None:
            field.set("hint", raw_hint)
        row.append(field)
        row.append(button("搜索", package=PACKAGE, bounds="[277,40][337,82]"))
        row.append(button("清除搜索词", package=PACKAGE, resource_id=f"{PACKAGE}:id/clear_query", bounds="[236,40][266,82]"))
        return tree(row, view(QUERY + "男", package=PACKAGE, bounds="[12,103][157,135]"))

    def screenshot():
        screen = app_screen()
        if device.page != "input" or "text" not in device.calls:
            return screen
        assert native_reads[-1] == now and now - native_reads[0] >= 1.6
        image = screen.image()
        changed = optical_readback == "different" or (before_tap and optical_readback == "changes before tap")
        text = QUERY + ("|" if optical_readback == "caret" else "女" if changed else "")
        image.paste(strips[text], field_box)
        return snapshot(image)

    def recognize_region(screen, region, timeout):
        box = (region.left, region.top, region.right, region.bottom)
        assert box == field_box and timeout > 0 and device.page == "input"
        crop = screen.image().crop(box).tobytes()
        matched, = [text for text, strip in strips.items() if strip.tobytes() == crop]
        reads.append(matched)
        # This OCR box starts at the padded crop edge, eight pixels outside the Android field.
        spans = [] if optical_readback == "unreadable" else [
            TextSpan(text=matched, bounds=Box(left=8, top=48, right=125, bottom=62), score=.5)]
        return TextResult(frame=FrameInfo.from_screen(screen), producer="fixture", spans=spans, elapsed_ms=1)

    reader = SearchTextReader()
    reader.backend = Mock()
    reader.backend.recognize_region.side_effect = recognize_region

    def tap(x, y):
        assert before_tap and device.held and (x, y) == (307, 61)
        assert reads[-1] == QUERY and device.value == QUERY
        device.calls.append("submit")
        device.page = "results"

    def on_step(step):
        nonlocal before_tap
        if step["status"] == "executing" and step.get("observation") == "点击搜索按钮":
            before_tap = True

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results"
            return goal_review()
        raise ModelError("No additional visual evidence in this replay.")

    device.read_ui_tree, device.screenshot, device.tap_ui_target = read_tree, screenshot, tap
    guard = Mock()
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, Mock(), guard, lambda c, _: c.check(), 3,
                             prepare_search_replacement=device.prepare_replacement, read_search_text=reader.read,
                             after_step=on_step)
    result = replay.finished.result(timeout=6)
    completed = optical_readback == "exact"
    assert result["status"] == ("completed" if completed else "stopped"), result
    assert device.calls == ["select all", "text"] + (["submit"] if completed else [])
    assert reads
    readback, = (tmp_path / "logs" / "phone-search" / "readback").glob("*.jsonl")
    records = [json.loads(line) for line in readback.read_text().splitlines()]
    fallback = next(row for row in records if row["event"] == "ocr_fallback")
    assert fallback["stage"] == "POST_PASTE_READBACK" and fallback["source"] == "active_window"
    assert (fallback["text"], fallback["hint"], fallback["reason"]) == (raw_text, raw_hint, reason)
    assert fallback["showing_hint"] is False
    assert "提示：" not in repr(replay.chat.snapshot(device.adb.serial, replay.turn)["execution"])
    if completed:
        assert set(reads) == {QUERY}
        guard.review.assert_called_once()
    if not completed:
        root = tmp_path / "logs" / "phone-search"
        log, = root.glob("*.jsonl")
        failures = [r for line in log.read_text().splitlines() if (r := json.loads(line)).get("field_crop")]
        failure, = failures
        assert failure["failure_reason"] == ("ocr_unreadable" if optical_readback == "unreadable" else "ocr_text_mismatch")
        assert failure["crop_bounds"] == [8, 32, 243, 90] and QUERY not in log.read_text()
        with Image.open(root / failure["field_crop"]) as saved:
            assert saved.crop((8, 8, 227, 50)).tobytes() == strips[reads[-1]].tobytes()
    if optical_readback == "caret":
        assert reads == [QUERY + "|"] and not before_tap
    if optical_readback == "different":
        assert reads[0] == QUERY + "女"
    if optical_readback == "unreadable":
        guard.review.assert_not_called()
        assert "未能读回完整原词" in result["reason"]
    if optical_readback == "changes before tap":
        assert before_tap and reads[0] == QUERY and reads[-1] == QUERY + "女"


@pytest.mark.parametrize("actionable_search_button", [True, False], ids=["submit existing query", "unrelated action"])
def test_retry_from_populated_autocomplete_skips_writing(tmp_path, monkeypatch, actionable_search_button):
    device = SuggestionPhone()
    device.value = QUERY
    app_tree = device.read_ui_tree

    def read_tree():
        if device.page != "input":
            return app_tree()
        device.read_values.append(device.value)
        row = view(package=PACKAGE, **{"class": "android.widget.LinearLayout"}, bounds="[10,35][348,92]")
        row.append(editor(device.value, package=PACKAGE, resource_id="", showing_hint_text="false", editable="true",
                          bounds="[16,40][235,82]"))
        row.append(button("搜索" if actionable_search_button else "分享", package=PACKAGE, bounds="[277,40][337,82]"))
        row.append(button("清除搜索词", resource_id=f"{PACKAGE}:id/clear_query", package=PACKAGE, bounds="[236,40][266,82]"))
        return tree(row, view(QUERY + "男", package=PACKAGE, bounds="[12,103][157,135]"))

    device.read_ui_tree = read_tree
    guard = Mock()

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results" and device.value == QUERY
            return goal_review()
        raise ModelError("No additional visual evidence in this replay.")

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, Mock(), guard, lambda c, _: c.check(), 3,
                             prepare_search_replacement=device.prepare_replacement)
    status = "completed" if actionable_search_button else "stopped"
    assert replay.finished.result(timeout=6)["status"] == status
    assert device.calls == (["submit"] if actionable_search_button else [])
    if actionable_search_button:
        guard.review.assert_called_once()
