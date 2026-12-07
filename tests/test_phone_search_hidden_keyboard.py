"""Dashboard search with a focused application editor and a hidden soft keyboard."""
from unittest.mock import Mock

import pytest
from PIL import ImageDraw

from mobile.device import MobileRuntime
from phone_agent.search_visual import SEARCH_FOCUS_REVIEW, SEARCH_FORM_REVIEW
from phone_agent.verification import GOAL_REVIEW
from test_dashboard_chat import await_status
from test_mobile_search_editor import filtered, hidden_keyboard
from test_phone_search_acceptance import ReportedEditor, start_dashboard
from test_phone_search_recovery import QUERY, form_review
from test_phone_ui_tree import view
from test_phone_verification import goal_review


@pytest.mark.parametrize(("case", "expected_calls"), [
    ("stable", ["text", "submit"]),
    ("opaque field", ["text", "submit"]),
    ("native field without connection", ["text", "submit"]),
    ("native field without connection or app button", ["text"]),
    ("opaque field without connection", []),
    ("ambiguous focus", []),
    ("connection changed before paste", []),
    ("connection changed after paste", ["text"]),
    ("connection changed before submit", ["text"]),
    ("keyboard search key", ["text"]),
    ("nonadjacent search button", ["text"]),
    ("partial readback", ["text"]),
])
def test_hidden_keyboard_search_from_dashboard(tmp_path, monkeypatch, case, expected_calls):
    report = hidden_keyboard()
    no_connection = "without connection" in case
    if no_connection:
        for identity in ("848a", "459b"):
            report = report.replace(f"android.inputmethodservice.RemoteInputConnection@{identity}", "null")
    unavailable_button = case in {"keyboard search key", "nonadjacent search button",
                                  "native field without connection or app button"}
    device = ReportedEditor(report, app_button=not unavailable_button)
    if case in {"opaque field", "opaque field without connection"}:
        device.native_field = lambda: view("搜索历史")
    elif case == "partial readback":
        native_field = device.native_field

        def hidden_value():
            field = native_field()
            field.set("text", "")
            return field

        device.native_field = hidden_value
    ImageDraw.Draw(device.surface).rectangle(tuple(device.keyboard.values()), fill="white")
    current = device.adb.command.return_value
    replacement = filtered(report.replace("@459b", "@b456"))

    def read_report(*args):
        if device.value and case == "connection changed after paste":
            return replacement
        return current

    device.adb.command.side_effect = read_report
    device.search_editor_snapshot = MobileRuntime(device.adb).search_editor_snapshot
    device.foreground_window = lambda _: b"search-page"
    device.prepare_bound_ime_search = Mock(side_effect=AssertionError("IME action requested"))
    planner, guard = Mock(), Mock()
    reviews = []

    def review(screen, candidate, request, timeout):
        nonlocal current
        binding = request["_model_binding"]
        reviews.append(binding)
        if binding is GOAL_REVIEW:
            assert device.page == "results" and device.value == QUERY
            return goal_review()
        assert request["app_button_only"] and request["system_search_editor"] == "keyboard_hidden"
        if request["before_input"]:
            assert binding is SEARCH_FOCUS_REVIEW and not device.value
            if case == "connection changed before paste":
                current = replacement
            return form_review(device, before_input=True, focused_search=case != "ambiguous focus")
        assert binding is SEARCH_FORM_REVIEW and device.value == QUERY
        if case == "keyboard search key":
            return form_review(device, submit_kind="ime_search", submit_label="搜索键",
                               submit_bounds=device.key, keyboard_bounds=device.keyboard)
        if case == "nonadjacent search button":
            return form_review(device, submit_bounds=dict(left=277, right=336, top=144, bottom=185))
        if case == "partial readback":
            return form_review(device, field_value=QUERY[:-1])
        return form_review(device)

    def after_step(step):
        nonlocal current
        if (case == "connection changed before submit" and step["status"] == "executing"
                and step.get("observation") == "点击搜索按钮"):
            current = replacement

    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, planner, guard,
                             lambda control, seconds: control.check(), 3, after_step=after_step)
    status = "completed" if "submit" in expected_calls else "stopped"
    assert replay.finished.result(timeout=5)["status"] == status
    step = await_status(replay.chat, status)["execution"]["steps"][-1]
    assert device.calls == expected_calls and not device.held
    assert step.get("receipts", []) == [
        {"text": "输入搜索词", "submit": "点击搜索按钮"}[call] for call in expected_calls
    ]
    if status == "completed":
        if no_connection:
            assert reviews == [GOAL_REVIEW]
            assert device.read_values[0] == "" and device.read_values[-1] == QUERY
        elif case == "opaque field":
            assert reviews == [SEARCH_FOCUS_REVIEW, SEARCH_FORM_REVIEW, GOAL_REVIEW]
        else:
            assert reviews == [SEARCH_FOCUS_REVIEW, GOAL_REVIEW]
        assert step["status"] == "verified"
    elif no_connection:
        assert reviews == []
    else:
        assert reviews[0] is SEARCH_FOCUS_REVIEW and GOAL_REVIEW not in reviews
    device.prepare_bound_ime_search.assert_not_called()
    planner.decide.assert_not_called()
