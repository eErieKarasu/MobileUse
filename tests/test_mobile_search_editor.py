"""Use the Android shell filter on AOSP-style dumps without connecting a device."""
import subprocess
from dataclasses import replace
from unittest.mock import Mock

import pytest

from mobile.adb import ADB, DeviceError, DeviceOffline
from mobile.device import MobileRuntime
from mobile.ime import EditorBlock, _COMMAND, _FILTER
from test_mobile_ime_search import PACKAGE, QUERY, device, snapshot


PKG = "com.example.notes"
# Current InputMethodService.dump and EditorInfo.dump(Printer, prefix) fields.
SERVICE = """Input method service state for com.android.inputmethod.latin.LatinIME@d3ce:
  mViewsCreated=true
  mDecorViewVisible=true mDecorViewWasVisible=true mWindowVisible=true mInShowWindow=false
  mInputBinding=InputBinding{android.os.BinderProxy@8be66 / uid 10300 / pid 21024}
  mInputConnection=android.inputmethodservice.RemoteInputConnection@848a
  mStartedInputConnection=android.inputmethodservice.RemoteInputConnection@459b
  mInputStarted=true mInputViewStarted=true mCandidatesViewStarted=false
  mInputEditorInfo:
    inputType=0x80001 imeOptions=0x10000003 privateImeOptions=private-value
    actionLabel=null actionId=0
    initialSelStart=0 initialSelEnd=0 initialToolType=0 initialCapsMode=0x0
    hintText=private-hint label=null
    packageName=com.example.notes autofillId=12:1 fieldId=124 fieldName=null
    hintLocales=null
  mShowInputRequested=true mLastShowInputRequested=false mShowInputFlags=0x1
  mIsInputViewShown=true mStatusIcon=0
"""
HISTORY = """Input Method Manager Service state:
  StartInput History for user 0:
  StartInput #10
    inputType=0x1 imeOptions=0x3 privateImeOptions=null
    packageName=com.example.notes fieldId=418
Input method client state for android.view.inputmethod.InputMethodManager@2d:
  mCurrentTextBoxAttribute:
    inputType=0x1 imeOptions=0x3 privateImeOptions=null
    actionLabel=null actionId=0
    packageName=com.example.notes fieldId=124 fieldName=null
"""


def filtered(dump):
    return subprocess.run(["sed", "-nE", _FILTER], input=dump.encode(), capture_output=True, check=True).stdout


def observe(dump, method="search_editor_state"):
    adb = Mock(spec=ADB)
    adb.command.return_value = filtered(dump)
    runtime = MobileRuntime(adb)
    state = getattr(runtime, method)(PKG)
    adb.command.assert_called_once_with("exec-out", _COMMAND)
    return state


def active(dump):
    return observe(dump, "search_editor_active")


@pytest.mark.parametrize(("options", "state"), [
    ("10000003", "search"), ("40000003", "text"), ("0", "text"), ("1", "text"), ("2", "text"),
    ("5", "text"), ("6", "text"), ("7", "text"), ("4", "blocked"), ("8", "blocked"),
])
def test_nonsearch_key_can_confirm_an_ordinary_editor_without_allowing_ime_search(options, state):
    dump = HISTORY + SERVICE.replace("imeOptions=0x10000003", f"imeOptions=0x{options}")
    assert observe(dump) == state
    assert active(dump) is (state == "search")


@pytest.mark.parametrize(("label", "action_id", "options", "state"), [
    ("搜索", 3, "3", "search"), ("搜尋", 0, "0", "search"), ("SeArCh", 10021, "1", "search"),
    ("null", 3, "3", "search"), ("搜索", 3, "40000003", "text"),
    ("搜索", 3, "4", "blocked"), ("搜索", 4, "3", "blocked"), ("搜索", 3, "5", "blocked"),
    ("null", 3, "0", "blocked"), ("PRIVATE搜索", 3, "3", "blocked"), ("发送", 3, "3", "blocked"),
])
def test_custom_ime_actions_require_consistent_search_evidence(label, action_id, options, state):
    dump = SERVICE.replace("actionLabel=null actionId=0", f"actionLabel={label} actionId={action_id}")
    dump = dump.replace("imeOptions=0x10000003", "imeOptions=0x" + options)
    assert observe(dump, "search_editor_snapshot") == (
        state, EditorBlock.ACTION if state == "blocked" else None, None if state == "blocked" else b"459b")
    report = filtered(dump)
    assert b"actionLabel" not in report and b"actionId" not in report
    if label != "null":
        assert label.encode() not in report


@pytest.mark.parametrize(("original", "changed"), [
    (PKG, "another.package"), ("0x80001", "0x00081"), ("0x80001", "0x20001"),
    ("mWindowVisible=true", "mWindowVisible=false"), ("mInputEditorInfo:", "mInputEditorInfo: null"),
    ("actionLabel=null actionId=0", "actionLabel=Send actionId=4"),
])
def test_activity_or_editor_contradiction_still_blocks_the_app_button_route(original, changed):
    assert observe(SERVICE.replace(original, changed)) == "blocked"
    assert observe(HISTORY) is None


def test_current_service_binds_a_search_editor_and_retains_only_noncontent_fields():
    assert active(HISTORY + SERVICE) is True
    assert active(SERVICE.replace("0x80001", "0x800b1")) is True
    older = SERVICE.replace("mDecorViewVisible=true mDecorViewWasVisible=true mWindowVisible=true",
                            "mWindowVisible=true mWindowWasVisible=true")
    assert active(older) is True
    safe = filtered(HISTORY + SERVICE)
    for sensitive in (b"private", b"hint", b"d3ce", b"initialSel", b"10300", b"BinderProxy"):
        assert sensitive not in safe


@pytest.mark.parametrize(("started", "identity"), [
    ("android.inputmethodservice.RemoteInputConnection@4A9b", b"4a9b"),
    ("vendor.ConnectionWithoutObjectId", None),
    ("null", None),
])
def test_snapshot_exposes_only_the_optional_started_connection_identity(started, identity):
    report = HISTORY + SERVICE.replace("0x80001", "0x20001").replace(
        "android.inputmethodservice.RemoteInputConnection@459b", started)
    assert observe(report, "search_editor_snapshot") == ("multiline", None, identity)
    assert observe(report, "search_editor_observation") == ("multiline", None)
    assert b"RemoteInputConnection" not in filtered(report)


@pytest.mark.parametrize(("dump", "block"), [
    ("No input method service.\n", EditorBlock.NO_SERVICE),
    ("Warning: Current input method client doesn't match the last focused window.\n" + SERVICE, EditorBlock.FOCUS),
    (SERVICE.replace("mInputViewStarted=true", "mInputViewStarted=false"), EditorBlock.KEYBOARD_TRANSITION),
    (SERVICE.replace(PKG, "private.owner"), EditorBlock.OWNER),
    (SERVICE.replace("0x80001", "0x81"), EditorBlock.PASSWORD),
    (SERVICE.replace("actionLabel=null actionId=0", "actionLabel=private actionId=4"), EditorBlock.ACTION),
    (SERVICE.replace("0x10000003", "0x10000004"), EditorBlock.ACTION),
])
def test_block_reasons_come_from_the_same_filtered_observation(dump, block):
    assert observe(dump, "search_editor_observation") == ("blocked", block)


def hidden_keyboard():
    dump = SERVICE
    for flag in ("mDecorViewVisible", "mWindowVisible", "mInputViewStarted", "mShowInputRequested", "mIsInputViewShown"):
        dump = dump.replace(f"{flag}=true", f"{flag}=false")
    return dump


def search_editor_with_mixed_keyboard_report():
    dump = hidden_keyboard().replace("mIsInputViewShown=false", "mIsInputViewShown=true")
    return (dump.replace("0x80001", "0x204001").replace("0x10000003", "0x3")
            .replace("actionLabel=null actionId=0", "actionLabel=search actionId=1648"))


def test_mixed_keyboard_report_exposes_only_a_bound_search_candidate():
    dump = search_editor_with_mixed_keyboard_report()
    assert observe(dump, "search_editor_snapshot") == ("search_keyboard_unconfirmed", None, b"459b")
    assert observe(dump) == "blocked" and active(dump) is False


@pytest.mark.parametrize(("original", "changed", "reason"), [
    ("mInputViewStarted=false", "mInputViewStarted=true", EditorBlock.KEYBOARD_TRANSITION),
    ("mShowInputRequested=false", "mShowInputRequested=true", EditorBlock.KEYBOARD_TRANSITION),
    ("mWindowVisible=false", "mWindowVisible=true", EditorBlock.KEYBOARD_TRANSITION),
    ("android.inputmethodservice.RemoteInputConnection@459b", "vendor.OpaqueConnection", EditorBlock.KEYBOARD_TRANSITION),
    ("android.inputmethodservice.RemoteInputConnection@848a", "null", EditorBlock.KEYBOARD_TRANSITION),
    ("0x204001", "0x220001", EditorBlock.KEYBOARD_TRANSITION),
    ("0x204001", "0xa1", EditorBlock.KEYBOARD_TRANSITION),
    ("imeOptions=0x3", "imeOptions=0x40000003", EditorBlock.KEYBOARD_TRANSITION),
    ("imeOptions=0x3", "imeOptions=0x4", EditorBlock.ACTION),
    ("actionLabel=search", "actionLabel=发送", EditorBlock.ACTION),
    ("0x204001", "0x81", EditorBlock.PASSWORD),
    (PKG, "another.package", EditorBlock.OWNER),
])
def test_mixed_keyboard_report_keeps_conflicts_and_other_transitions_blocked(original, changed, reason):
    dump = search_editor_with_mixed_keyboard_report().replace(original, changed)
    assert observe(dump, "search_editor_snapshot") == ("blocked", reason, None)


@pytest.mark.parametrize("field", ["80001", "20001", "400b1", "a1"])
def test_hidden_keyboard_exposes_a_bound_receiver_only_for_independent_review(field):
    dump = HISTORY + hidden_keyboard().replace("0x80001", "0x" + field)
    assert observe(dump, "search_editor_snapshot") == ("keyboard_hidden", None, b"459b")
    assert observe(dump) == "blocked" and active(dump) is False


@pytest.mark.parametrize(("original", "changed", "block"), [
    (PKG, "other.package", EditorBlock.OWNER),
    ("0x80001", "0x20081", EditorBlock.PASSWORD),
    ("0x80001", "0x20041", EditorBlock.MESSAGE),
    ("0x80001", "0x2", EditorBlock.FIELD),
    ("0x10000003", "0x10000004", EditorBlock.ACTION),
])
def test_hidden_keyboard_still_reports_explicit_receiver_conflicts(original, changed, block):
    assert observe(hidden_keyboard().replace(original, changed), "search_editor_snapshot") == ("blocked", block, None)
    assert not block.waitable


@pytest.mark.parametrize(("original", "changed", "block"), [
    ("mInputStarted=true", "mInputStarted=false", EditorBlock.NOT_STARTED),
    ("InputBinding{android.os.BinderProxy@8be66 / uid 10300 / pid 21024}", "null", EditorBlock.UNBOUND),
    ("android.inputmethodservice.RemoteInputConnection@459b", "null", EditorBlock.UNIDENTIFIED_CONNECTION),
    ("android.inputmethodservice.RemoteInputConnection@459b", "vendor.OpaqueConnection", EditorBlock.UNIDENTIFIED_CONNECTION),
    ("mShowInputRequested=false", "mShowInputRequested=true", EditorBlock.KEYBOARD_TRANSITION),
])
def test_hidden_keyboard_requires_a_started_identifiable_connection_and_consistent_view(original, changed, block):
    assert observe(hidden_keyboard().replace(original, changed), "search_editor_snapshot") == ("blocked", block, None)
    assert block.waitable


def test_unbound_connection_missing_editor_and_partial_hidden_report_have_distinct_results():
    dump = hidden_keyboard().replace("android.inputmethodservice.RemoteInputConnection@459b", "null")
    dump = dump.replace("android.inputmethodservice.RemoteInputConnection@848a", "null")
    assert observe(dump, "search_editor_snapshot") == ("blocked", EditorBlock.NO_CONNECTION, None)
    before, editor = hidden_keyboard().split("  mInputEditorInfo:")
    after = editor[editor.index("  mShowInputRequested="):]
    assert observe(before + "  mInputEditorInfo: null\n" + after, "search_editor_snapshot") == (
        "blocked", EditorBlock.NO_EDITOR, None)
    partial = hidden_keyboard().replace("mIsInputViewShown=false", "unrecognized=false")
    assert observe(partial, "search_editor_snapshot") == ("blocked", EditorBlock.INCOMPLETE, None)
    assert not EditorBlock.INCOMPLETE.waitable


@pytest.mark.parametrize(("field", "state"), [
    ("20001", "multiline"), ("400b1", "multiline"), ("600b1", "multiline"),
    ("a1", "unrecognized"), ("f1", "unrecognized"), ("200f1", "unrecognized"),
])
def test_live_text_fields_requiring_visual_evidence_never_authorize_legacy_search(field, state):
    dump = SERVICE.replace("0x80001", f"0x{field}")
    assert observe(dump, "search_editor_observation") == (state, None)
    assert observe(dump) == "blocked" and active(dump) is False


@pytest.mark.parametrize("field", ["20001", "400b1", "a1", "f1"])
@pytest.mark.parametrize(("original", "changed", "block"), [
    (PKG, "another.package", EditorBlock.OWNER),
    ("0x10000003", "0x10000004", EditorBlock.ACTION),
    ("actionLabel=null actionId=0", "actionLabel=Send actionId=4", EditorBlock.ACTION),
])
def test_foreign_owner_or_unsafe_action_precedes_any_soft_field_classification(field, original, changed, block):
    dump = SERVICE.replace("0x80001", f"0x{field}").replace(original, changed)
    assert observe(dump, "search_editor_observation") == ("blocked", block)


@pytest.mark.parametrize(("field", "detail"), [
    ("20081", EditorBlock.PASSWORD), ("91", EditorBlock.PASSWORD), ("e1", EditorBlock.PASSWORD),
    ("12", EditorBlock.PASSWORD), ("20041", EditorBlock.MESSAGE), ("40051", EditorBlock.MESSAGE),
    ("0", EditorBlock.NULL_FIELD), ("2", EditorBlock.FIELD), ("3", EditorBlock.FIELD), ("4", EditorBlock.FIELD),
    ("21", EditorBlock.FIELD), ("31", EditorBlock.FIELD), ("d1", EditorBlock.FIELD),
])
def test_protected_message_and_nonsearch_fields_remain_hard_conflicts(field, detail):
    dump = SERVICE.replace("0x80001", f"0x{field}")
    assert observe(dump, "search_editor_observation") == ("blocked", detail)


def test_null_field_does_not_authorize_typing_or_override_the_receiver():
    dump = SERVICE.replace("0x80001", "0x0")
    assert active(dump) is False and not EditorBlock.NULL_FIELD.waitable
    assert observe(dump.replace(PKG, "another.package"), "search_editor_snapshot") == ("blocked", EditorBlock.OWNER, None)
    assert observe(dump.replace("0x10000003", "0x4"), "search_editor_snapshot") == ("blocked", EditorBlock.ACTION, None)


@pytest.mark.parametrize(("original", "changed"), [
    (PKG, "another.package"), ("0x80001", "0x00081"), ("0x80001", "0x00091"),
    ("0x80001", "0x000e1"), ("0x80001", "0x20001"), ("0x80001", "0x40001"),
    ("0x80001", "0x00002"), ("0x10000003", "0x10000004"), ("0x10000003", "0x40000003"),
    ("actionLabel=null actionId=0", "actionLabel=Send actionId=4"),
    ("mInputViewStarted=true", "mInputViewStarted=false"), ("mInputStarted=true", "mInputStarted=false"),
    ("mWindowVisible=true", "mWindowVisible=false"), ("mShowInputRequested=true", "mShowInputRequested=false"),
    ("mDecorViewVisible=true", "mDecorViewVisible=false"),
    ("mIsInputViewShown=true", "mIsInputViewShown=false"), ("mInputEditorInfo:", "mInputEditorInfo: null"),
    ("InputBinding{android.os.BinderProxy@8be66 / uid 10300 / pid 21024}", "null"),
])
def test_conflicting_live_input_vetoes_search_even_if_history_matches(original, changed):
    assert active(HISTORY + SERVICE.replace(original, changed)) is False


def test_unbound_and_conflicting_focus_are_definite_but_partial_or_foreign_formats_are_unknown():
    assert active(HISTORY + "No input method service.\n") is False
    assert active(HISTORY + "Warning: Current input method client doesn't match the last focused window.\n" + SERVICE) is False
    both_closed = SERVICE.replace("android.inputmethodservice.RemoteInputConnection@848a", "null").replace(
        "android.inputmethodservice.RemoteInputConnection@459b", "null")
    assert active(both_closed) is False
    for dump in (HISTORY, HISTORY + SERVICE + SERVICE, SERVICE.replace("0x80001", "N/A"),
                 SERVICE.replace("mIsInputViewShown=true", "visible=true"), "Permission Denial"):
        assert active(dump) is None


def test_query_failures_keep_lost_device_distinct_from_missing_diagnostic_capability():
    adb = Mock(spec=ADB)
    runtime = MobileRuntime(adb)
    adb.command.side_effect = DeviceError("tool unavailable")
    assert runtime.search_editor_active(PKG) is None
    adb.command.side_effect = DeviceOffline()
    with pytest.raises(DeviceOffline):
        runtime.search_editor_active(PKG)


@pytest.mark.parametrize("state", [True, False, None])
def test_opaque_keyboard_can_corroborate_a_focused_application_editor_but_never_bind_a_submit_key(state):
    runtime = device(snapshot(label="", key_id="custom_surface"))
    runtime.search_editor_active = Mock(return_value=state)
    editor = runtime.read_ime_search_editor(PACKAGE)
    assert (editor is not None) is (state is True)
    if editor:
        assert editor.sole_package == PACKAGE
    runtime.search_editor_active.assert_called_once_with(PACKAGE)
    assert not runtime.has_ime_search(PACKAGE)
    assert runtime.prepare_ime_search(PACKAGE, QUERY) is None
    assert runtime.search_editor_active.call_count == 1


@pytest.mark.parametrize("changes", [{}, {"label": "发送"}, {"focused": False}, {"password": True},
                                    {"package": "another.app"}, {"overlay": True}])
def test_matching_or_conflicting_window_evidence_does_not_repeat_system_checks(changes):
    runtime = device(snapshot(**changes))
    runtime.search_editor_active = Mock(return_value=True)
    assert (runtime.read_ime_search_editor(PACKAGE) is not None) == (not changes)
    runtime.search_editor_active.assert_not_called()


@pytest.mark.parametrize("updates", [
    {}, {"bounds": (0, 1, 100, 26)}, {"path": (0, 0)}, {"resource_id": "another"},
    {"package": "another.app"}, {"class_name": "android.widget.TextView"},
])
def test_bound_ime_key_checks_the_visually_identified_field_in_the_same_snapshot(updates):
    runtime = device(snapshot())
    editor = runtime.read_ime_search_editor(PACKAGE).nodes[0]
    runtime.adb.command.reset_mock()
    send = runtime.prepare_bound_ime_search(PACKAGE, QUERY, replace(editor, **updates))
    assert callable(send) == (not updates)
    assert runtime.adb.command.call_count == 1
