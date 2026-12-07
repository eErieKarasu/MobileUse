"""Pre-paste decisions on a synthetic search-suggestions page with an anonymous editor."""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from models.base import ModelError
from phone_agent.search_visual import SEARCH_FOCUS_REVIEW
from phone_agent.verification import GOAL_REVIEW
from test_dashboard_chat import await_status
from test_phone_search_acceptance import start_dashboard
from test_phone_search_dec4 import DecemberSearchPhone, MULTILINE, PACKAGE
from test_phone_search_recovery import QUERY, form_review
from test_phone_ui_tree import button, editor, tree, view
from test_phone_verification import goal_review


class SuggestionPhone(DecemberSearchPhone):
    def __init__(self, case="ready"):
        super().__init__(MULTILINE, focus_known=True, starts_on_feed=False)
        self.case = case
        self.rotation = 0

    def read_ui_tree(self):
        if self.page != "input":
            return super().read_ui_tree()
        self.read_values.append(self.value)
        field = editor(self.value, package=PACKAGE, resource_id="", showing_hint_text="false",
                       focused=str(self.case != "accessibility focus").lower(), accessibility_focused="true",
                       editable=str(self.case != "read only").lower(), bounds="[16,40][266,82]")
        row = view(package=PACKAGE, **{"class": "android.widget.LinearLayout"}, bounds="[10,35][348,92]")
        row.append(field)
        row.append(button("搜索", package=PACKAGE, bounds="[277,40][337,82]" if self.case != "far button" else "[277,340][337,382]"))
        heading = view("猜你想搜" if self.case != "no heading" else "历史记录", package=PACKAGE, bounds="[10,185][112,215]")
        history = view("历史记录", package=PACKAGE, bounds="[10,98][112,129]")
        controls = [row, history, heading]
        if self.case == "second editor":
            controls.append(editor(package=PACKAGE, resource_id="", focused="false", bounds="[16,300][266,340]"))
        if self.case == "covered editor":
            controls.append(button("其他操作", package=PACKAGE, bounds=field.get("bounds")))
        if self.case == "covered button":
            controls.append(button("其他操作", package=PACKAGE, bounds="[277,40][337,82]"))
        if self.case == "clickable suggestion":
            suggestion = button("更多", package=PACKAGE, bounds="[10,185][145,235]")
            suggestion.append(heading)
            controls[-1] = suggestion
        return replace(tree(*controls), display_rotation=self.rotation)


@pytest.mark.parametrize("case", [
    "ready", "no heading", "accessibility focus", "read only", "second editor", "far button",
    "covered editor", "covered button", "clickable suggestion", "window changes", "orientation changes", "loses evidence",
])
def test_android_search_suggestions_evidence_precedes_visual_focus_review(tmp_path, monkeypatch, case):
    device = SuggestionPhone(case)
    planner, guard = Mock(), Mock()
    planner.decide.side_effect = ModelError("fixture cannot locate a new entry")
    form_reviews = []

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results" and device.value == QUERY
            return goal_review()
        form_reviews.append(request["_model_binding"])
        raise ModelError("fixture cannot confirm an ambiguous form")

    def before_dispatch(step):
        if step["status"] == "executing" and step.get("observation") == "全选并粘贴搜索词":
            if case == "window changes":
                device.foreground_window = lambda package: b"a different window"
            elif case == "orientation changes":
                device.rotation = 2
            elif case == "loses evidence":
                device.case = "no heading"

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda c, _: c.check(), 3,
                             prepare_search_replacement=device.prepare_replacement, after_step=before_dispatch)
    result = replay.finished.result(timeout=8)
    if case == "ready":
        assert result["status"] == "completed"
        assert device.calls == ["select all", "text", "submit"]
        assert not form_reviews and guard.review.call_count == 1
    else:
        assert result["status"] == "stopped", result
        assert not device.calls
        if case in {"no heading", "second editor", "far button", "covered button", "clickable suggestion"}:
            assert form_reviews == [SEARCH_FOCUS_REVIEW]
        if case == "covered editor":
            assert not form_reviews


@pytest.mark.parametrize("outcome", [
    "immediate", "next event", "ambiguous", "new window", "new connection", "rotation", "visual timeout",
])
def test_geometry_conflict_gets_bounded_readonly_recovery_without_repeating_visual_review(tmp_path, monkeypatch, outcome):
    device = SuggestionPhone("no heading")
    planner, guard = Mock(), Mock()
    reviewed = False
    native_rechecks = []

    def review(screen, candidate, request, timeout):
        nonlocal reviewed
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results"
            return goal_review()
        assert request["_model_binding"] is SEARCH_FOCUS_REVIEW and not reviewed
        reviewed = True
        if outcome not in {"next event", "ambiguous"}:
            device.case = "ready"
        if outcome == "new window":
            device.foreground_window = lambda pkg: b"new window"
        if outcome == "new connection":
            device.report = device.report.replace(b"StartedInputConnection active 459b", b"StartedInputConnection active 5abc")
        if outcome == "rotation":
            device.rotation = 2
        if outcome == "visual timeout":
            raise TimeoutError()
        # The boxes have no vertical overlap, as in the Dec 4 incident.
        return form_review(device, before_input=True, field_bounds=dict(left=10, top=2, right=330, bottom=22))

    def wait(control, seconds):
        control.check()
        if reviewed and not device.calls and seconds:
            native_rechecks.append(seconds)
            if outcome == "next event":
                device.case = "ready"

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, wait, 3,
                             prepare_search_replacement=device.prepare_replacement)
    result = replay.finished.result(timeout=8)
    completed = outcome in {"immediate", "next event", "visual timeout"}
    assert result["status"] == ("completed" if completed else "stopped"), result
    assert device.calls == (["select all", "text", "submit"] if completed else [])
    assert len(native_rechecks) <= 1
    assert guard.review.call_count == 1 + int(completed)
    steps = await_status(replay.chat, result["status"])["execution"]["steps"]
    assert steps[-1]["target_resolution"] == ("confirmed" if completed else "unknown")
    assert any("待确认" in check["reason"] for step in steps for check in step.get("attempts", []))
    if outcome == "ambiguous":
        assert "仍缺少" in result["reason"]


@pytest.mark.parametrize("outcome", ["confirmed", "different receiver", "append to existing", "different window"])
def test_newly_exposed_editor_is_independently_bound_at_paste_dispatch(tmp_path, monkeypatch, outcome):
    device = SuggestionPhone()
    native_tree = device.read_ui_tree
    exposed = recovery = False
    phases = []

    def read_tree():
        if not exposed:
            return tree(view("推荐", package=PACKAGE))
        current = native_tree()
        if recovery and outcome == "different receiver":
            return replace(current, nodes=tuple(replace(n, resource_id="new_input") if n.focused else n for n in current.nodes))
        return current

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            phases.append("results")
            return goal_review()
        phases.append("focus")
        assert not exposed and request["_model_binding"] is SEARCH_FOCUS_REVIEW
        return form_review(device, before_input=True, contents="empty", field_value=None,
                           field_bounds=dict(left=10, top=2, right=330, bottom=22))

    def on_step(step):
        nonlocal exposed, recovery
        if step["status"] == "executing" and step.get("observation") in {"全选并粘贴搜索词", "输入搜索词"}:
            exposed = True
            if outcome == "different window":
                device.foreground_window = lambda _: b"replacement"
        if step.get("target_resolution") == "unknown":
            recovery = True

    device.read_ui_tree = read_tree
    planner, guard = Mock(), Mock()
    guard.review.side_effect = review
    replace_text = None if outcome == "append to existing" else device.prepare_replacement
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard, lambda c, _: c.check(), 3,
                             prepare_search_replacement=replace_text, after_step=on_step)
    result = replay.finished.result(timeout=8)
    completed = outcome == "confirmed"
    assert result["status"] == ("completed" if completed else "stopped"), result
    assert exposed and recovery and phases == ["focus"] + (["results"] if completed else [])
    assert device.calls == (["select all", "text", "submit"] if completed else [])
