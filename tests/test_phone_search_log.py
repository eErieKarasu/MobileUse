import json
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mobile.adb import DeviceOffline
from phone_agent import service
from phone_agent.control import ChatControl, ChatHalted
from phone_agent.search import _SearchScreen
from phone_agent.search_visual import ReadbackConflict, SearchConflict, VisibleForm, native_bounds
from phone_agent.steps import TurnSteps
from test_phone_ui_tree import editor, tree


QUERY = "目标正文不应入日志"
OLD_TEXT = "输入框旧文字不应入日志"
SERIAL = "private-serial"
MODEL_REASON = "private-model-response"


def readback_conflict():
    node = tree(editor(OLD_TEXT, showing_hint_text="false")).nodes[0]
    review = SimpleNamespace(contents="entered_text", field_value=QUERY, reason=MODEL_REASON)
    form = VisibleForm(review, native_bounds(node), None, Mock(), "multiline", native_receiver=node,
                       query=QUERY, before_input=False, before_paste_text=OLD_TEXT)
    with pytest.raises(ReadbackConflict) as caught:
        form.check_contents(node)
    return caught.value


@pytest.fixture
def run_chat(tmp_path, monkeypatch):
    config = tmp_path / "settings" / "config.yaml"
    config.parent.mkdir()
    config.write_text("logs_dir: custom-logs\n", encoding="utf-8")
    monkeypatch.setattr(service, "ADB", Mock())
    monkeypatch.setattr(service, "MobileRuntime", Mock())

    def run(error, **options):
        monkeypatch.setattr("tasks.runner.run_tasks", Mock(side_effect=error))
        return service.run_configured_chat(config, "搜索" + QUERY, [], ChatControl(), pytest.fail,
                                           resolve_device=lambda _: SERIAL, **options)
    return run


@pytest.mark.parametrize("override", [False, True])
def test_readback_conflicts_append_only_local_time_and_host_reason(run_chat, tmp_path, monkeypatch, override):
    configured = tmp_path / "settings" / "custom-logs"
    root = tmp_path / "dashboard-logs" if override else configured
    options = {"logs_root": root} if override else {}
    moment = datetime.now().astimezone()
    monkeypatch.setattr(service, "datetime", Mock(now=lambda: moment))
    error = readback_conflict()
    for _ in range(2):
        assert run_chat(error, **options) == {"status": "stopped", "reason": str(error)}

    path = root / "phone-search" / f"{moment.date()}.jsonl"
    body = path.read_text(encoding="utf-8")
    expected = {"timestamp": moment.isoformat(), "reason": str(error)}
    assert [json.loads(line) for line in body.splitlines()] == [expected, expected]
    assert not any(secret in body for secret in (QUERY, OLD_TEXT, SERIAL, MODEL_REASON))
    assert [p for p in root.rglob("*") if p.is_file()] == [path]
    if override:
        assert not configured.exists()


def test_unwritable_log_keeps_the_original_stopped_reason(run_chat, tmp_path):
    root = tmp_path / "not-a-directory"
    root.write_text("existing file", encoding="utf-8")
    error = readback_conflict()
    result = run_chat(error, logs_root=root)
    assert result == {"status": "stopped", "reason": str(error) + " 本地搜索日志未写入。"}
    assert root.read_text(encoding="utf-8") == "existing file"


@pytest.mark.parametrize(("error", "status", "reason"), [
    (ChatHalted("已停止操作。"), "stopped", "已停止操作。"),
    (SearchConflict("搜索窗口已改变。"), "stopped", "搜索窗口已改变。"),
    (DeviceOffline("unlogged ADB detail"), "failed", DeviceOffline.user_reason),
])
def test_other_failures_keep_their_status_and_create_no_search_log(run_chat, tmp_path, error, status, reason):
    assert run_chat(error) == {"status": status, "reason": reason}
    assert not (tmp_path / "settings" / "custom-logs").exists()


@pytest.mark.parametrize("lost", [False, True])
def test_native_pre_dispatch_record_exposes_the_compared_evidence_without_content(tmp_path, lost):
    node = tree(editor(OLD_TEXT, resource_id="private-id", bounds="[16,40][266,82]")).nodes[0]
    expected = _SearchScreen(node, None, search_role="suggestions", window=b"private-window", connection=b"private-ime")
    observed = None if lost else replace(expected, native_receiver=replace(node, text=QUERY, bounds=(16, 40, 264, 82)),
                                          window=b"different-window", search_role=None, needs_review=True)
    archive = Mock()
    steps = TurnSteps(None, on_search_geometry=lambda row: service._write_search_log(tmp_path, row), on_search_review_frame=archive)
    reason = "editor_unavailable" if lost else "search_evidence_changed"
    steps.record_native_search_check(reason, expected, observed)
    logfile, = (tmp_path / "phone-search").glob("*.jsonl")
    body = logfile.read_text()
    row = json.loads(body)
    assert row["stage"] == "PRE_PASTE_DISPATCH" and row["failure_reason"] == reason
    assert row["expected"]["editor_bounds"] == [16, 40, 266, 82]
    assert row["observed"]["editor_bounds"] == (None if lost else [16, 40, 264, 82])
    assert row["same_connection"] is (None if lost else True)
    assert row["same_window"] is (None if lost else False)
    assert row["same_path"] is (None if lost else True)
    assert all(value not in body for value in [QUERY, OLD_TEXT, "private-id", "private-window", "private-ime", "different-window"])
    archive.assert_not_called()


@pytest.mark.parametrize("case", ["changed_bounds", "changed_receiver", "hint_only", "missing"])
def test_post_paste_native_readback_diagnostic_has_comparable_evidence_without_raw_data(tmp_path, case):
    node = tree(editor(OLD_TEXT, resource_id="private-id", bounds="[16,40][266,82]")).nodes[0]
    expected = VisibleForm(SimpleNamespace(), native_bounds(node), None, Mock(), "multiline", native_receiver=node,
                           query=QUERY, window=b"private-window", connection=b"private-ime", display_rotation=0)
    after = replace(node, text=QUERY, showing_hint=False, bounds=(16, 40, 254, 82))
    observed = _SearchScreen(after, None, connection=expected.connection, window=expected.window, display_rotation=0)
    reason, match = "receiver_changed", True
    if case == "changed_receiver":
        observed = replace(observed, native_receiver=replace(after, resource_id="other-id", path=(3, 4), text=OLD_TEXT,
                                                             focused=False), window=b"other-window", connection=b"other-ime")
        match = False
    elif case == "hint_only":
        observed = replace(observed, native_receiver=None, check_editor=replace(after, showing_hint=True))
        reason, match = "readback_unavailable", None
    elif case == "missing":
        observed, reason, match = None, "editor_unavailable", None
    archive = Mock()
    steps = TurnSteps(None, on_search_geometry=lambda row: service._write_search_log(tmp_path, row), on_search_review_frame=archive)
    steps.record_native_search_check(reason, expected, observed, stage="POST_PASTE_READBACK", native_text_matches=match)
    logfile, = (tmp_path / "phone-search").glob("*.jsonl")
    body = logfile.read_text()
    row = json.loads(body)
    assert (row["stage"], row["source"], row["failure_reason"]) == ("POST_PASTE_READBACK", "android", reason)
    assert row["expected"]["editor_bounds"] == [16, 40, 266, 82]
    assert row["observed"]["editor_bounds"] == (None if observed is None else [16, 40, 254, 82])
    assert row["observed"]["focused"] is (None if observed is None else case != "changed_receiver")
    assert row["observed_showing_hint"] is (None if observed is None else case == "hint_only")
    assert row["native_text_matches"] is match
    for key in ("same_window", "same_connection", "same_path", "same_parent_path", "same_resource_id"):
        assert row[key] is (None if observed is None else case != "changed_receiver")
    assert row["same_bounds"] is (None if observed is None else False)
    assert all(secret not in body for secret in (QUERY, OLD_TEXT, "private-id", "other-id", "private-window",
                                                "private-ime", "other-window", "other-ime"))
    archive.assert_not_called()


@pytest.mark.parametrize("android_catches_up", [True, False])
def test_geometry_disagreement_records_both_rects_and_uses_fresh_native_evidence(
        tmp_path, monkeypatch, android_catches_up):
    from phone_agent.verification import GOAL_REVIEW
    from test_phone_search_acceptance import start_dashboard
    from test_phone_search_incident import GOAL, MultilineHintPhone
    from test_phone_search_recovery import QUERY as term, form_review
    from test_phone_verification import goal_review

    device = MultilineHintPhone("explicit")
    native_tree = device.read_ui_tree
    expose_value = False
    attempts = []

    def read_tree():
        observed = native_tree()
        if device.calls and not expose_value:
            return replace(observed, nodes=tuple(replace(n, text="") if n.focused else n for n in observed.nodes))
        return observed

    def review(screen, candidate, request, timeout):
        nonlocal expose_value
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results"
            return goal_review()
        if request["before_input"]:
            return form_review(device, before_input=True)
        attempts.append("readback")
        expose_value = android_catches_up
        return form_review(device, field_value=term, field_bounds=dict(left=80, right=180, top=51, bottom=101))

    device.read_ui_tree = read_tree
    guard = Mock()
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, Mock(), guard, lambda control, _: control.check(), 3,
                             goal=GOAL, prepare_search_replacement=lambda serial: lambda word: device.paste(serial, word))
    result = replay.finished.result(timeout=8)
    assert result["status"] == ("completed" if android_catches_up else "stopped")
    assert attempts == ["readback"] and device.calls == ["text"] + (["submit"] if android_catches_up else [])
    log_file, = (tmp_path / "logs" / "phone-search").glob("*.jsonl")
    body = log_file.read_text()
    assert term not in body and "Example" not in body
    rows = [json.loads(line) for line in body.splitlines()]
    failed, = [r for r in rows if r["stage"] == "POST_PASTE_VERIFICATION" and r["source"] == "visual_review"]
    assert failed["android_input_rect"] == [53, 51, 1167, 101]
    assert failed["vision_editor_rect"] == [80, 51, 180, 101] and failed["coverage"] == 1
    assert failed["source"] == "visual_review" and failed["screen_size"] == [1293, 810]
    assert failed["reported_rect"] == failed["vision_editor_rect"]
    assert failed["center_inside"] and failed["failure_reason"] == "editor_overlap_below_half"
