"""Read-only submission from a previously populated autocomplete page."""
from unittest.mock import Mock

from PIL import Image
import pytest

from models.base import ModelError
from perception.text import TextSpan
from perception.types import Box
from phone_agent.verification import GOAL_REVIEW
from test_dashboard_chat import await_status
from test_phone_search_acceptance import start_dashboard
from test_phone_search_dec4 import PACKAGE
from test_phone_search_frames import snapshot
from test_phone_search_recovery import QUERY
from test_phone_search_suggestions import SuggestionPhone
from test_phone_ui_tree import button, editor, tree, view
from test_phone_verification import goal_review


def populated_replay(tmp_path, monkeypatch, case, screen, reader, completions=None):
    device = SuggestionPhone()
    old_screen, old_tree = device.screenshot, device.read_ui_tree
    device.value = QUERY
    named_reading = {"decorated": "搜索, " + QUERY, "mismatch": QUERY + "女", "empty": "",
                     "wrong OCR": "搜索, " + QUERY, "unreadable": "搜索, " + QUERY}
    field_value = named_reading.get(case, QUERY)
    dispatching = False
    def current_tree():
        if device.page != "input":
            return old_tree()
        attrs = {"showing_hint_text": "true"} if case == "placeholder" else {}
        row = view(package=PACKAGE, bounds="[120,117][1863,240]", **{"class": "android.widget.LinearLayout"})
        row.append(editor(field_value, resource_id="", package=PACKAGE, bounds="[166,118][1601,239]", **attrs))
        row.append(button("清除搜索词", resource_id=PACKAGE + ":id/clear_query", package=PACKAGE, bounds="[1611,138][1694,218]"))
        label = "分享" if case == "different button" and dispatching else "搜索"
        row.append(button(label, package=PACKAGE, bounds="[1707,118][1860,239]"))
        children = [row]
        if case not in {"no completions", "visual completions"}:
            children.append(view(QUERY + "男", package=PACKAGE, bounds="[105,412][493,484]", **{"class": "android.view.ViewGroup"}))
        return tree(*children)

    def on_step(step):
        nonlocal dispatching
        if step["status"] == "executing" and step.get("observation") == "点击搜索按钮":
            dispatching = True

    def review(frame, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results"
            return goal_review()
        raise ModelError("No remote form evidence in this fixture")

    def submit(x, y):
        assert device.value == QUERY and dispatching and (x, y) == (1783, 178)
        device.calls.append("submit")
        device.page = "results"

    device.screenshot = lambda: screen() if device.page == "input" else old_screen()
    device.read_ui_tree, device.tap_ui_target = current_tree, submit
    if case == "window switch":
        device.foreground_window = lambda pkg: b"other window" if dispatching else b"input"
    guard = Mock()
    guard.review.side_effect = review
    run = start_dashboard(tmp_path, monkeypatch, device, Mock(), guard, lambda c, _: c.check(), 3,
                          prepare_search_replacement=device.prepare_replacement, read_search_text=reader, after_step=on_step,
                          read_search_completions=completions)
    return run, device, guard


@pytest.mark.parametrize("case", ["literal", "decorated", "empty", "unreadable", "wrong OCR", "placeholder",
                                  "mismatch", "no completions", "visual completions", "different button", "window switch"])
def test_autocomplete_without_hint_marker_binds_current_field_and_submit(tmp_path, monkeypatch, case):
    frame = snapshot(Image.new("RGB", (1904, 600), "white"))
    def read(frame, bounds, timeout, *, populated_autocomplete, **kwargs):
        assert populated_autocomplete and (bounds.left, bounds.top, bounds.right, bounds.bottom) == (166, 118, 1600, 238)
        if case == "unreadable":
            return None
        return TextSpan(text=QUERY + "女" if case == "wrong OCR" else QUERY,
                        bounds=Box(left=166, top=156, right=414, bottom=199), score=1)

    reader = Mock(side_effect=read)
    observe_list = Mock(return_value=case == "visual completions")
    run, device, guard = populated_replay(tmp_path, monkeypatch, case, lambda: frame, reader, observe_list)
    completed = case in {"literal", "decorated", "empty", "visual completions"}
    status = "completed" if completed else "stopped"
    result = run.finished.result(timeout=10)
    assert result["status"] == status, result
    assert device.calls == (["submit"] if completed else [])
    if completed:
        guard.review.assert_called_once()
        if case in {"decorated", "empty"}:
            reader.assert_called_once()
        else:
            reader.assert_not_called()
        assert await_status(run.chat, status)["execution"]["steps"][-1]["receipts"] == ["点击搜索按钮"]
    if case in {"placeholder", "mismatch", "no completions"}:
        reader.assert_not_called()
    if case in {"literal", "placeholder", "mismatch"}:
        observe_list.assert_not_called()
    if case == "visual completions":
        assert observe_list.called and observe_list.call_args.args[2] == QUERY
