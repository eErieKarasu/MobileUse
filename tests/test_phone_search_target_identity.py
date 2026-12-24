"""Dec 5 Android observations; the node IDs, hierarchy and returned contents are simulated."""
from dataclasses import replace
import json
from unittest.mock import Mock

import pytest

from models.base import ModelError
from perception.text import TextSpan
from perception.types import Box
from phone_agent.target_identity import TargetFingerprint, TargetIdentity, compare_targets
from phone_agent.verification import GOAL_REVIEW
from test_dashboard_chat import await_status
from test_phone_search_acceptance import start_dashboard
from test_phone_search_recovery import QUERY
from test_phone_search_suggestions import SuggestionPhone
from test_phone_ui_tree import PKG, button, editor, tree, view
from test_phone_verification import goal_review


FIELD = (166, 118, 2736, 239)
RESIZED = (166, 118, 2737, 239)


@pytest.mark.parametrize(("change", "expected"), [
    ("exact", TargetIdentity.MATCH), ("different hierarchy", TargetIdentity.SAME_LOGICAL_TARGET),
    ("one pixel", TargetIdentity.SAME_LOGICAL_TARGET), ("two candidates", TargetIdentity.AMBIGUOUS),
    ("lost focus", TargetIdentity.CHANGED), ("new window", TargetIdentity.CHANGED),
    ("new field id", TargetIdentity.CHANGED), ("private", TargetIdentity.CHANGED),
])
def test_compare_search_target_without_connection_marker(change, expected):
    node, = tree(editor(resource_id=PKG + ":id/query", editable="true")).nodes
    first = TargetFingerprint(replace(node, bounds=FIELD), b"window", None, 1, 1, True)
    following = first
    if change == "different hierarchy":
        following = replace(first, editor=replace(first.editor, path=(0, 2, 1)))
    elif change == "one pixel":
        following = replace(first, editor=replace(first.editor, bounds=RESIZED), search_confirmed=False)
    elif change == "two candidates":
        following = replace(first, editor=replace(first.editor, path=(1,)), editor_count=2)
    elif change == "lost focus":
        following = replace(first, editor=replace(first.editor, focused=False))
    elif change == "new window":
        following = replace(first, window=b"other")
    elif change == "new field id":
        following = replace(first, editor=replace(first.editor, resource_id=PKG + ":id/message"))
    elif change == "private":
        following = replace(first, editor=replace(first.editor, password=True))
    assert compare_targets(first, following, after_paste=change == "one pixel").status == expected


@pytest.mark.parametrize("case", ["literal", "decorated", "22:48 readback", "incomplete", "hint", "cannot read", "focus lost",
                                  "persistent duplicate", "transient duplicate", "different window", "different id",
                                  "delayed text", "missing marker", "replaced marker", "point sample wrapper",
                                  "missing editor after paste"])
def test_search_rechecks_live_target_and_reads_exact_text_before_submit(tmp_path, monkeypatch, case):
    device = SuggestionPhone()
    app = device.foreground
    original_tree = device.read_ui_tree
    validating = False
    checks_before_write = 0
    reads_after_write = 0

    def receiver(_):
        marker = None
        if case in {"missing marker", "replaced marker"} and not validating:
            marker = b"initial"
        if case == "replaced marker" and "text" in device.calls:
            marker = b"another"
        return "multiline", None, marker

    device.search_receiver_snapshot = receiver

    def app_tree(*, window_reader=False, point=None):
        nonlocal checks_before_write, reads_after_write
        pasted = "text" in device.calls
        if device.page != "input":
            return original_tree()
        if pasted and case == "missing editor after paste":
            return tree(view("其他页面", package=app))
        if validating and not pasted:
            checks_before_write += 1
        text = device.value
        if pasted:
            reads_after_write += 1
            text = {"decorated": "搜索, " + QUERY, "22:48 readback": "搜索, " + QUERY,
                    "incomplete": QUERY[:-1], "cannot read": ""}.get(case, text)
            if case == "delayed text" and reads_after_write == 1:
                text = QUERY[:-1]
        box = RESIZED if pasted else FIELD
        field = editor(text, package=app, resource_id=app + (":id/other" if validating and case == "different id" else ":id/a1b"),
                       editable="true", focused=str(not (validating and case == "focus lost")).lower(),
                       **({"showing_hint_text": "true"} if pasted and case == "hint" else {}),
                       bounds=f"[{box[0]},{box[1]}][{box[2]},{box[3]}]")
        if pasted and case == "22:48 readback":
            field.set("hint", "")
        row = view(package=app, **{"class": "android.widget.LinearLayout"}, bounds="[95,115][2998,247]")
        if case == "point sample wrapper" and point is not None:
            wrapper = view(package=app, bounds=field.get("bounds"), **{"class": "android.widget.FrameLayout"})
            wrapper.append(field)
            field = wrapper
        row.extend([field, button("搜索", package=app, bounds="[2800,118][2994,239]")])
        nodes = [row]
        if not pasted:
            nodes.append(view("猜你想搜", package=app, bounds="[120,400][340,470]"))
        if validating and not pasted and (case == "persistent duplicate" or (case == "transient duplicate" and checks_before_write == 1)):
            nodes.append(editor("其他", package=app, bounds="[166,518][2736,639]"))
        if window_reader:
            wrapper = view(package=app, bounds="[0,0][3040,1904]", **{"class": "android.widget.FrameLayout"})
            wrapper.extend(nodes)
            nodes = [wrapper]
        return replace(tree(*nodes), display_rotation=1)

    # The first observation is the point-checked app-window tree; the dispatch reading uses
    # the ordinary hierarchy, with a different path to the same input at identical coordinates.
    device.read_ui_tree = lambda: app_tree() if validating or device.page != "input" else None
    device.read_focused_app_editor = lambda package, point: app_tree(window_reader=True, point=point)
    device.foreground_window = lambda _: b"another" if validating and case == "different window" else b"same"
    def on_step(step):
        nonlocal validating
        if step["status"] == "executing" and step.get("operation") == "全选并粘贴搜索词":
            validating = True

    def submit(x, y):
        assert device.held and (x, y) == (2897, 178)
        device.calls.append("submit")
        device.page = "results"

    def review(frame, candidate, request, timeout):
        if case == "missing editor after paste" and request["_model_binding"] is not GOAL_REVIEW:
            raise ModelError("No independent evidence of a search field on the new page.")
        assert request["_model_binding"] is GOAL_REVIEW and device.page == "results"
        return goal_review()

    def read_text(screen, field, timeout, **kwargs):
        assert case != "22:48 readback", "The confirmed Android field already exposes the entire query"
        assert field.right == RESIZED[2] - 1 and "text" in device.calls
        if case == "decorated":
            return TextSpan(text=QUERY, bounds=Box(left=180, top=150, right=450, bottom=190), score=1)
        return None

    device.tap_ui_target = submit
    guard = Mock()
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, Mock(), guard, lambda control, _: control.check(), 3,
                             prepare_search_replacement=device.prepare_replacement, read_search_text=read_text,
                             after_step=on_step)
    result = replay.finished.result(timeout=8)
    completed = case in {"literal", "decorated", "22:48 readback", "transient duplicate", "delayed text",
                         "missing marker", "point sample wrapper"}
    assert result["status"] == ("completed" if completed else "stopped"), result
    stopped_before_paste = case in {"focus lost", "persistent duplicate", "different window", "different id"}
    assert device.calls == ([] if stopped_before_paste else ["select all", "text"] + (["submit"] if completed else []))
    if case in {"persistent duplicate", "transient duplicate"}:
        assert checks_before_write == 2
    if case == "replaced marker":
        assert "系统连接" in result["reason"]
    if completed:
        guard.review.assert_called_once()
        logfile, = (tmp_path / "logs" / "phone-search").glob("*.jsonl")
        records = [json.loads(s) for s in logfile.read_text().splitlines()]
        before, after = [r for r in records if r["stage"].endswith("TARGET_MATCH")]
        assert before["same_path"] is False and before["expected"]["multi_window"] and not before["observed"]["multi_window"]
        assert before["expected"]["role"] == before["observed"]["role"] == "suggestions"
        assert after["observed"]["role"] is None
        assert after["same_path"] and after["expected"]["editor_bounds"] == list(FIELD)
        assert after["observed"]["editor_bounds"] == list(RESIZED) and after["same_connection"] is None
        assert before["target_identity"] == after["target_identity"] == "same_logical_target"
        assert after["native_text_matches"] is (None if case == "decorated" else case != "delayed text")
        assert QUERY not in logfile.read_text()
        if case == "22:48 readback":
            readback, = (logfile.parent / "readback").glob("*.jsonl")
            reads = [json.loads(line) for line in readback.read_text().splitlines()]
            assert len(reads) >= 2
            assert all(r["event"] == "android_read" and r["reason"] == "labelled_text_match"
                       and r["text"] == "搜索, " + QUERY and r["hint"] == "" and r["showing_hint"] is None for r in reads)


@pytest.mark.parametrize("case", ["literal", "late Android text", "app window", "native mismatch",
                                  "window mismatch", "changed before tap", "changed receiver",
                                  "extra after label", "short after label", "label is hint", "label changed before tap"])
def test_post_paste_android_readback_never_needs_an_image_with_native_text(tmp_path, monkeypatch, case):
    device = SuggestionPhone()
    original_tree, original_screen = device.read_ui_tree, device.screenshot
    active_reads = []
    window_reads = []
    before_submit = False
    preview_frames = []

    def on_step(step):
        nonlocal before_submit
        if step["status"] == "executing" and step.get("operation") == "点击搜索按钮":
            assert step["search_input"] == "typed"
            before_submit = True

    def with_text(current, text, resource_id="query"):
        return replace(current, nodes=tuple(replace(n, text=text, resource_id=resource_id, showing_hint=None)
                                            if n.focused else n for n in current.nodes))

    def active_tree():
        current = original_tree()
        if device.page != "input" or "text" not in device.calls:
            return with_text(current, device.value)
        active_reads.append(True)
        if case in {"extra after label", "short after label", "label is hint", "label changed before tap"}:
            body = {"extra after label": QUERY + "女", "short after label": QUERY[:-1]}.get(case, QUERY)
            if case == "label changed before tap" and before_submit:
                body += "女"
            return replace(current, nodes=tuple(replace(n, text="搜索, " + body, hint="", hint_present=True,
                                                         showing_hint=True if case == "label is hint" else None)
                                                if n.focused else n for n in current.nodes))
        if case == "native mismatch":
            return with_text(current, QUERY + "女")
        if case == "late Android text" and len(active_reads) == 1:
            return with_text(current, "")
        if case in {"app window", "window mismatch", "changed before tap", "changed receiver"}:
            return with_text(current, "搜索, " + QUERY)
        return with_text(current, QUERY)

    def app_window(package, point):
        assert package == device.foreground and device.page == "input" and "text" in device.calls
        window_reads.append(point)
        if case == "label is hint":
            return active_tree()
        value = QUERY + "女" if case == "window mismatch" or (case == "changed before tap" and point) else QUERY
        return with_text(original_tree(), value, "other" if case == "changed receiver" else "query")

    def screenshot():
        screen = original_screen()
        if device.page == "input" and "text" in device.calls:
            assert before_submit, "Took a screenshot to verify native text"
            preview_frames.append(screen)
        return screen

    device.read_ui_tree, device.read_focused_app_editor, device.screenshot = active_tree, app_window, screenshot
    guard, local_ocr = Mock(), Mock(side_effect=AssertionError("Unexpected OCR"))
    guard.review.side_effect = lambda *args: goal_review() if device.page == "results" else pytest.fail("form review")
    replay = start_dashboard(tmp_path, monkeypatch, device, Mock(), guard, lambda c, _: c.check(), 3,
                             prepare_search_replacement=device.prepare_replacement, read_search_text=local_ocr,
                             after_step=on_step)
    result = replay.finished.result(timeout=8)
    completed = case in {"literal", "late Android text", "app window"}
    assert not preview_frames
    step = await_status(replay.chat, result["status"])["execution"]["steps"][-1]
    assert "receipt_previews" not in step
    assert result["status"] == ("completed" if completed else "stopped"), result
    assert device.calls == ["select all", "text"] + (["submit"] if completed else [])
    local_ocr.assert_not_called()
    logfile, = (tmp_path / "logs" / "phone-search" / "readback").glob("*.jsonl")
    rows = [json.loads(line) for line in logfile.read_text().splitlines()]
    assert all(row["event"] == "android_read" for row in rows)
    if case == "app window":
        assert [(row["source"], row["text"], row["native_text_matches"]) for row in rows[:3]] == [
            ("active_window", "搜索, " + QUERY, None), ("active_window", "搜索, " + QUERY, None),
            ("focused_app_window", QUERY, True)]
    if case == "changed receiver":
        assert all(row["source"] == "active_window" for row in rows)
    if case == "label changed before tap":
        assert before_submit and rows[0]["native_text_matches"] is True and rows[-1]["reason"] == "labelled_text_mismatch"
    if case in {"literal", "late Android text", "native mismatch", "extra after label", "short after label", "label changed before tap"}:
        assert not window_reads
    elif case in {"app window", "changed before tap"}:
        assert window_reads == [None, (307, 61)]
    elif case in {"window mismatch", "label is hint"}:
        assert len(window_reads) > 1 and all(point is None for point in window_reads)
    else:
        assert window_reads == [None]
