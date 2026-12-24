from unittest.mock import Mock

import pytest

from core.schemas import TargetBounds
from phone_agent.control import ChatHalted
from phone_agent.search_visual import GeometryConflict, ReadbackConflict, form_current, inspect_editor_geometry
from core.settings import Limits
from test_phone_search import PKG
from test_phone_search_form_diagnostics import observe
from test_phone_search_recovery import OpaqueSearchPage, form_review
from test_phone_ui_tree import editor, tree


@pytest.mark.parametrize(("left", "coverage", "inside", "failure"), [
    (150, 1.00, True, None),
    (80, .80, True, None),
    (79, .79, True, "text_coverage_below_80_percent"),
    (50, .50, False, "text_center_outside_editor"),
    (0, .00, False, "text_center_outside_editor"),
])
def test_text_coverage_uses_inclusive_pixel_boxes_and_the_actual_center(left, coverage, inside, failure):
    field = TargetBounds(left=100, top=200, right=399, bottom=259)
    word = TargetBounds(left=left, top=215, right=left + 99, bottom=244)
    geometry = inspect_editor_geometry(field, word, kind="text", before_input=False)
    assert geometry["android_input_size"] == [300, 60]
    assert geometry["vision_size"] == [100, 30]
    assert geometry["stage"] == "POST_PASTE_VERIFICATION"
    assert geometry["old_verification"] == "FAILED"
    assert geometry["coverage"] == coverage and geometry["center_inside"] is inside
    assert geometry["failure_reason"] == failure
    assert geometry["new_verification"] == ("FAILED" if failure else "PASSED")


def search_page():
    device = OpaqueSearchPage()
    device.value = "私有查询"
    device.read_ui_tree = lambda: tree(editor(device.value, bounds="[16,40][266,82]", showing_hint_text="false"))
    return device, Mock(), Mock()


@pytest.mark.parametrize("kind", ["editor", "entered_text", None])
def test_text_only_bounds_can_locate_a_submit_button_only_with_explicit_semantics(kind):
    device, guard, steps = search_page()
    narrow = dict(left=30, top=50, right=79, bottom=69)
    options = {"field_bounds_kind": kind} if kind else {}
    guard.review.return_value = form_review(device, field_bounds=narrow, **options)
    if kind == "entered_text":
        form = observe(device, guard, steps, before_input=False, query=device.value)
        assert form.field == device.field and form.button == device.submit_box
        assert form_current(device, PKG, form, Limits(), lambda: 30, steps)
    else:
        with pytest.raises(GeometryConflict) as caught:
            observe(device, guard, steps, before_input=False, query=device.value)
        assert caught.value.geometry == steps.record_geometry.call_args.args[0]
    steps.record_geometry.assert_called_once()
    geometry = steps.record_geometry.call_args.args[0]
    assert geometry["old_verification"] == "FAILED"
    assert geometry["vision_rect_kind"] == ("text" if kind == "entered_text" else "editor")
    assert device.value not in repr(geometry)


def test_button_only_review_uses_bound_native_value_and_rechecks_it_at_dispatch():
    device, guard, steps = search_page()
    receiver = device.read_ui_tree().nodes[0]
    guard.review.return_value = form_review(device, field_bounds=None, field_value=None,
                                          focused_search=False, contents="unclear")
    form = observe(device, guard, steps, before_input=False, query=device.value, verified_editor=receiver)
    assert guard.review.call_args.args[2]["submit_only"]
    assert form.value == device.value and form.field == device.field and form.button == device.submit_box
    assert form_current(device, PKG, form, Limits(), lambda: 30, steps)
    device.value = "已经换了内容"
    with pytest.raises(ReadbackConflict):
        form_current(device, PKG, form, Limits(), lambda: 30, steps)
    steps.record_geometry.assert_not_called()


@pytest.mark.parametrize("kind", ["suggestion", "no native editor", "placeholder"])
def test_text_box_requires_real_entered_text_inside_the_native_editor(kind):
    device, guard, steps = search_page()
    if kind == "no native editor":
        device.read_ui_tree = lambda: None
    narrow = dict(left=30, top=120 if kind == "suggestion" else 50, right=79, bottom=139 if kind == "suggestion" else 69)
    guard.review.return_value = form_review(device, field_bounds=narrow, field_bounds_kind="entered_text",
                                            contents="placeholder" if kind == "placeholder" else "entered_text")
    with pytest.raises(ChatHalted):
        observe(device, guard, steps, before_input=False, query=device.value)
    if kind == "suggestion":
        assert steps.record_geometry.call_args.args[0]["failure_reason"] == "text_center_outside_editor"


def test_button_only_review_rejects_a_button_on_an_unrelated_row():
    device, guard, steps = search_page()
    receiver = device.read_ui_tree().nodes[0]
    guard.review.return_value = form_review(device, submit_bounds=dict(left=277, top=144, right=336, bottom=185))
    form = observe(device, guard, steps, before_input=False, query=device.value, verified_editor=receiver)
    assert form.button is None and form.value == device.value


@pytest.mark.parametrize("change", ["stable", "wrong pixels", "different native text", "became hint", "exposed native text"])
def test_ocr_button_review_uses_the_current_frames_and_cannot_override_native_text(change):
    device, guard, steps = search_page()
    query = device.value
    raw = ""
    hint = "false"
    device.read_ui_tree = lambda: tree(editor(raw, bounds="[16,40][266,82]", showing_hint_text=hint))
    receiver = device.read_ui_tree().nodes[0]
    frames = [device.screenshot(), device.screenshot()]
    device.screenshot = Mock(side_effect=frames)
    guard.review.return_value = form_review(device, field_bounds=None, field_value=None,
                                           focused_search=False, contents="unclear")
    verify = Mock(side_effect=[True, change != "wrong pixels"])
    form = observe(device, guard, steps, before_input=False, query=query, verified_editor=receiver, verify_readback=verify)
    assert form.value == query and form.button == device.submit_box
    assert verify.call_args.args[0] is frames[0] and guard.review.call_args.args[0] is frames[0]
    if change == "became hint":
        hint = "true"
    elif change == "different native text":
        raw = "换词"
    elif change == "exposed native text":
        raw = query
    if change in {"stable", "exposed native text"}:
        assert form_current(device, PKG, form, Limits(), lambda: 30, steps)
    else:
        with pytest.raises(ReadbackConflict):
            form_current(device, PKG, form, Limits(), lambda: 30, steps)
    if change in {"stable", "wrong pixels"}:
        assert verify.call_count == 2 and verify.call_args.args[0] is frames[1]
    else:
        verify.assert_called_once()


def test_uncertain_ocr_rejects_the_button_review_before_calling_the_model():
    device, guard, steps = search_page()
    query, device.value = device.value, ""
    with pytest.raises(ReadbackConflict):
        observe(device, guard, steps, before_input=False, query=query, verified_editor=device.read_ui_tree().nodes[0],
                verify_readback=lambda screen, node: False)
    guard.review.assert_not_called()


def test_focus_change_during_pre_tap_ocr_invalidates_the_button():
    device, guard, steps = search_page()
    query, device.value = device.value, ""
    receiver = device.read_ui_tree().nodes[0]
    guard.review.return_value = form_review(device)
    calls = []

    def read(screen, node):
        if calls:
            device.read_ui_tree = lambda: tree(editor(query, resource_id="different_field", bounds="[16,40][266,82]"))
        calls.append(node)
        return True

    form = observe(device, guard, steps, before_input=False, query=query, verified_editor=receiver, verify_readback=read)
    with pytest.raises(ChatHalted, match="接收框在复核时发生改变"):
        form_current(device, PKG, form, Limits(), lambda: 30, steps)
