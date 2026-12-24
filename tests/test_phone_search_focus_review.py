from threading import Event
from time import monotonic
from unittest.mock import Mock

from PIL import Image
import pytest

from models.base import ModelTimeout, Reply
from phone_agent.search_visual import FocusReviewBudget, FocusReviewTimeout, GeometryConflict
from core.settings import Limits
from test_phone_search_form_diagnostics import observe
from test_phone_search_frames import snapshot
from test_phone_search_recovery import OpaqueSearchPage, form_review
from test_phone_ui_tree import editor, tree, view


def test_submit_review_has_its_own_deadline_and_no_input_receipt_on_timeout():
    phone, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    guard.review.side_effect = ModelTimeout("private", retryable=True)
    with pytest.raises(FocusReviewTimeout, match="提交控件核验超时，未发送搜索"):
        observe(phone, guard, steps, before_input=False)
    assert 0 < guard.review.call_args.args[-1] <= Limits().search_focus_review_seconds
    assert "未发送搜索" in steps.diagnose.call_args.args[0]
    assert not phone.calls


def test_pre_paste_review_respects_wall_clock_when_provider_does_not_return():
    phone, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    release, exited = Event(), Event()
    budget = FocusReviewBudget(Limits(search_focus_review_seconds=.1))

    def late_reply(screen, candidate, request, timeout):
        try:
            assert 0 < timeout <= .1
            release.wait(4)
            return form_review(phone, before_input=True)
        finally:
            exited.set()

    guard.review.side_effect = late_reply
    start = monotonic()
    try:
        with pytest.raises(FocusReviewTimeout, match="超时"):
            observe(phone, guard, steps, focus_budget=budget)
        assert monotonic() - start < 2 and not exited.is_set()
        assert steps.record_geometry.call_args.args[0]["review_outcome"] == "timeout"
    finally:
        release.set()
    assert exited.wait(2) and not phone.calls
    with pytest.raises(FocusReviewTimeout):
        observe(phone, guard, steps, focus_budget=budget)
    assert guard.review.call_count == 1 and steps.record_geometry.call_count == 1


def test_pre_paste_visual_call_limit_is_shared_by_rechecks():
    phone, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    budget = FocusReviewBudget(Limits(search_focus_review_attempts=1))
    guard.review.return_value = form_review(phone, before_input=True, focused_search=False)
    with pytest.raises(FocusReviewTimeout, match="次数"):
        observe(phone, guard, steps, focus_budget=budget)
    assert guard.review.call_count == 1 and steps.record_geometry.call_count == 1


def test_reported_december_bounds_map_back_to_the_status_bar_on_full_size_frame():
    phone, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    screen = snapshot(Image.new("RGB", (1904, 3040), "white"))
    phone.screenshot = lambda: screen
    content = view(resource_id="android:id/content", **{"class": "android.widget.FrameLayout"},
                   bounds="[0,100][1904,3000]")
    content.append(editor(resource_id="anonymous", bounds="[166,118][1600,239]"))
    phone.read_ui_tree = lambda: tree(content, view(resource_id="android:id/statusBarBackground",
                                                    bounds="[0,0][1904,100]"))
    rect = dict(left=30, top=10, right=890, bottom=30)
    raw = form_review(phone, before_input=True, field_bounds=rect)
    guard.review.return_value = Reply(raw.raw, 1, {}, "normalized_1000")
    with pytest.raises(GeometryConflict) as error:
        observe(phone, guard, steps, query="海边正常穿搭")
    actual_frame, _, request, _ = guard.review.call_args.args
    assert actual_frame is screen and request["editor_candidate_region"]["bounds"] == [0, 100, 1903, 2999]
    assert request["editor_candidate_region"]["original_size"] == [1904, 3040]
    data = error.value.geometry
    assert data["reported_rect"] == [30, 10, 890, 30]
    assert data["vision_editor_rect"] == [57, 30, 1694, 91]
    assert data["android_input_rect"] == [166, 118, 1599, 238]
    assert data["overlap_height"] == 0 and data["failure_reason"] == "editor_outside_app_content"
    assert data["native_outside_candidate_region"] is False
    assert error.value.display_rotation == 0
    record = steps.record_geometry.call_args
    assert record.kwargs["screen"] is record.kwargs["model_input"] is actual_frame
    assert data["native_focus_evidence"]["focused"] and data["native_focus_evidence"]["app_editor_count"] == 1
    assert data["native_focus_evidence"]["text_relation"] == "empty_reading"
    assert data["native_focus_evidence"]["same_row_submit_label_visible"] is False
    assert data["native_focus_evidence"]["query_completion_label_visible"] is False
