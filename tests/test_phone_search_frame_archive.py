import base64
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from hashlib import sha256
from io import BytesIO
import json
from unittest.mock import Mock

import httpx
from PIL import Image, ImageColor
import pytest

from models.remote import RemoteVisionModel
from perception.screenshot import Screenshot
from phone_agent.search_diagnostics import ANDROID_COLOR, ENTRY_CANDIDATE_COLOR, ENTRY_DISPATCH_COLOR, VISION_COLOR, save_review_frames
from phone_agent.search_visual import SEARCH_FOCUS_REVIEW
from phone_agent.steps import TurnSteps
from phone_agent.verification import result_candidate
from settings import ModelSettings


def screen_for(image):
    png = BytesIO()
    image.save(png, format="PNG")
    return Screenshot.from_png(png.getvalue())


def geometry(**overrides):
    return {
        "stage": "PRE_PASTE_VERIFICATION", "source": "visual_review", "vision_rect_kind": "editor",
        "android_input_rect": [16, 40, 247, 82], "vision_editor_rect": [11, 8, 320, 23],
        "reported_rect": [30, 10, 890, 30], "reported_space": "normalized_1000", "coverage": 0.0,
        "failure_reason": "editor_overlap_below_half", **overrides,
    }


def observe(root, entry, original, supplied, **mapping):
    rows = []
    steps = TurnSteps(None, on_search_geometry=rows.append, on_search_review_frame=partial(save_review_frames, root))
    steps.record_geometry(entry, screen=original, model_input=supplied, **mapping)
    assert rows == [entry]
    return root / "phone-search" / entry["frame_manifest"]


def test_archived_input_is_the_configured_model_payload_and_boxes_overlay_the_source(tmp_path, monkeypatch):
    image = Image.new("RGB", (360, 760), "white")
    image.putpixel((20, 16), (23, 42, 89))
    original = screen_for(image)
    payload_images = []

    def reply(request):
        body = json.loads(request.content)["messages"][-1]["content"]
        url, = (item["image_url"]["url"] for item in body if item["type"] == "image_url")
        payload_images.append(base64.b64decode(url.split(",", 1)[1]))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]})

    monkeypatch.setenv("TEST_FRAME_ARCHIVE_KEY", "fixture")
    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        model = RemoteVisionModel(ModelSettings(name="offline-fixture", api_key_env="TEST_FRAME_ARCHIVE_KEY",
                                                coordinate_space="normalized_1000"), client)
        model.review(original, result_candidate("搜索", "核对编辑框。"), {"_model_binding": SEARCH_FOCUS_REVIEW}, 1)

    entry = geometry()
    path = observe(tmp_path, entry, original, original, display_rotation=0)
    manifest = json.loads(path.read_text())
    assert manifest["frame_id"] == entry["frame_id"] and manifest["screenshot_size"] == [360, 760]
    assert manifest["vision_raw_bounds"] == [30, 10, 890, 30]
    assert manifest["android_bounds"] == entry["android_input_rect"]
    assert manifest["vision_mapped_bounds"] == entry["vision_editor_rect"]
    assert manifest["crop_offset"] == [0, 0] and manifest["client_resize_scale_xy"] == [1, 1]
    assert manifest["display_rotation"] == 0 and manifest["provider_internal_preprocessing"] == "unobserved"
    assert (path.parent / "screen.png").read_bytes() == original.png
    assert payload_images == [(path.parent / "model-input.png").read_bytes()]
    assert manifest["screenshot_sha256"] == manifest["model_input_sha256"] == sha256(original.png).hexdigest()
    with Image.open(path.parent / "overlay.png") as overlay:
        assert overlay.size == image.size and overlay.getpixel((20, 16)) == image.getpixel((20, 16))
        assert overlay.getpixel((16, 40)) == ImageColor.getrgb(ANDROID_COLOR)
        assert overlay.getpixel((11, 8)) == ImageColor.getrgb(VISION_COLOR)
    assert not path.parent.stat().st_mode & 0o077
    assert all(not p.stat().st_mode & 0o077 for p in path.parent.iterdir())
    assert "fixture" not in path.read_text()


def test_transformed_model_input_is_saved_separately_and_missing_boxes_are_explicit(tmp_path):
    original = screen_for(Image.new("RGB", (300, 600), "#babcce"))
    model_input = screen_for(original.image().crop((8, 22, 208, 222)).resize((100, 100)))
    entry = geometry(vision_editor_rect=None, reported_rect=None, failure_reason="review_timeout")
    path = observe(tmp_path, entry, original, model_input, crop_offset=(8, 22), crop_size=(200, 200))
    manifest = json.loads(path.read_text())
    assert (path.parent / "model-input.png").read_bytes() == model_input.png
    assert manifest["screenshot_sha256"] != manifest["model_input_sha256"]
    assert manifest["model_input_size"] == [100, 100] and manifest["crop_offset"] == [8, 22]
    assert manifest["client_resize_scale_xy"] == [.5, .5]
    assert manifest["display_rotation"] is manifest["vision_mapped_bounds"] is manifest["vision_raw_bounds"] is None
    assert manifest["failure_reason"] == "review_timeout"


@pytest.mark.parametrize("outcome", ["dispatched", "rejected", "unconfirmed"])
def test_entry_archive_distinguishes_planner_verifier_and_actual_dispatch(tmp_path, outcome):
    planner = screen_for(Image.new("RGB", (400, 700), "white"))
    reviewer = screen_for(Image.new("RGB", (400, 700), "ivory")) if outcome != "rejected" else None
    window = {"owner": "system", "bounds": [0, 0, 399, 75]}
    event = dict(stage="SEARCH_ENTRY", review_outcome=outcome, reported_space="normalized_1000",
                 reported_rect=[90, 50, 580, 100], reported_point=[150, 75],
                 vision_entry_rect=[36, 35, 231, 70], candidate_point=[60, 52],
                 android_entry_rect=[43, 38, 230, 65], dispatch_point=[75, 56],
                 failure_reason=None if outcome == "dispatched" else "owner_unconfirmed", window_evidence=window)
    result = save_review_frames(tmp_path, event, screen=planner, model_input=planner, review_screen=reviewer)
    path = tmp_path / "phone-search" / result["frame_manifest"]
    manifest = json.loads(path.read_text())
    assert manifest["model_input_source"].endswith("planner") and manifest["overlay_frame"].startswith("screen.png")
    assert (path.parent / "screen.png").read_bytes() == (path.parent / "model-input.png").read_bytes() == planner.png
    assert manifest["reported_point"] == [150, 75] and manifest["candidate_point"] == [60, 52]
    assert manifest["vision_raw_bounds"] == [90, 50, 580, 100] and manifest["vision_entry_rect"] == [36, 35, 231, 70]
    assert manifest["android_bounds"] == event["android_entry_rect"] and manifest["window_evidence"] == window
    assert manifest["failure_reason"] == event["failure_reason"] and manifest["review_outcome"] == outcome
    if reviewer:
        assert (path.parent / manifest["files"]["review"]).read_bytes() == reviewer.png
        assert manifest["review_sha256"] == sha256(reviewer.png).hexdigest() != manifest["model_input_sha256"]
        assert manifest["review_captured_at_monotonic"] == reviewer.captured_at and manifest["review_size"] == [400, 700]
    else:
        assert not (path.parent / "review.png").exists() and "review" not in manifest["files"]
        assert manifest["review_captured_at_monotonic"] is manifest["review_size"] is manifest["review_sha256"] is None
    with Image.open(path.parent / "overlay.png") as overlay:
        assert overlay.getpixel((68, 52)) == ImageColor.getrgb(ENTRY_CANDIDATE_COLOR)
        assert overlay.getpixel((43, 38)) == ImageColor.getrgb(ANDROID_COLOR)
        assert overlay.getpixel((36, 35)) == ImageColor.getrgb(VISION_COLOR)
        assert overlay.getpixel((75, 56)) == ImageColor.getrgb(ENTRY_DISPATCH_COLOR if outcome == "dispatched" else "white")
    assert manifest["dispatch_point"] == (event["dispatch_point"] if outcome == "dispatched" else None)
    assert all(not item.stat().st_mode & 0o077 for item in path.parent.iterdir())


def test_archive_preserves_native_focus_evidence_without_inventing_a_visual_box(tmp_path):
    native = {"editable": True, "showing_hint": None, "input_focused": True}
    frame = screen_for(Image.new("RGB", (400, 700), "white"))
    path = observe(tmp_path, geometry(native_focus_evidence=native, reported_rect=None, vision_editor_rect=None), frame, frame)
    manifest = json.loads(path.read_text())
    assert manifest["native_focus_evidence"] == native
    assert manifest["vision_raw_bounds"] is manifest["vision_mapped_bounds"] is None


@pytest.mark.parametrize(("failure", "code", "sent"), [
    ("timeout", "review_timeout", True), ("invalid", "invalid_review", True), ("denied", "review_rejected", True),
    ("capture", "review_capture_unavailable", False), ("dimensions", "review_dimensions_changed", False),
    ("stale", "review_expired", True), ("interrupted", "review_interrupted", True),
])
def test_dashboard_keeps_actual_planner_and_only_the_invoked_review_frame_on_failed_entry(
        tmp_path, monkeypatch, failure, code, sent):
    from dataclasses import replace
    from models.base import ModelTimeout, Reply
    from perception.screenshot import ScreenshotError
    from phone_agent.control import ChatHalted
    from test_phone_chat_runtime import guard_verdict
    from test_phone_search_acceptance import VisualEntry, entry_plan, start_dashboard
    from test_phone_ui_tree import button, tree

    phone, planner, guard = VisualEntry(), Mock(), Mock()
    planner.decide.return_value = entry_plan(tap_purpose="search_entry")
    make_frame = phone.search_bar_frame
    if failure == "denied":
        phone.read_ui_tree = lambda: tree(button("推荐", resource_id="entry_pill", bounds="[9,61][90,89]"))

    def entry_frame(number):
        if number == 2 and failure == "capture":
            raise ScreenshotError("fixture could not capture review frame")
        if number == 2 and failure == "dimensions":
            return screen_for(Image.new("RGB", (100, 148), "ivory"))
        frame = make_frame(number)
        return replace(frame, captured_at=frame.captured_at - 200) if number == 2 and failure == "stale" else frame

    def review(screen, candidate, context, timeout):
        assert context["_reference_screen"] is phone.entry_frames[0] and screen is phone.entry_frames[1]
        if failure == "timeout":
            raise ModelTimeout("fixture did not return", retryable=True)
        if failure == "interrupted":
            raise ChatHalted("fixture stopped while waiting for the entry reviewer")
        if failure == "invalid":
            return Reply("{}", 0, {})
        return guard_verdict(False, "offline guard", allow=failure != "denied", target_safe=failure != "denied")

    phone.search_bar_frame = entry_frame
    guard.review.side_effect = review
    run = start_dashboard(tmp_path, monkeypatch, phone, planner, guard, lambda c, _: c.check(), 2)
    run.finished.result(timeout=5)
    assert not phone.calls and guard.review.call_count == int(sent)
    root = tmp_path / "logs" / "phone-search"
    log, = root.glob("*.jsonl")
    rows = map(json.loads, log.read_text().splitlines())
    row, = (record for record in rows if record["stage"] == "SEARCH_ENTRY")
    path = root / row["frame_manifest"]
    manifest = json.loads(path.read_text())
    assert row["failure_reason"] == manifest["failure_reason"] == code and row["dispatch_point"] is None
    assert (path.parent / "model-input.png").read_bytes() == phone.entry_frames[0].png
    reviewer = path.parent / "review.png"
    assert reviewer.exists() is sent
    if sent:
        proposal = guard.review.call_args.args[1].move.args
        assert row["review_candidate_point"] == manifest["review_candidate_point"] == [proposal.x, proposal.y]
        if failure == "denied":
            assert row["candidate_point"] != row["review_candidate_point"]
        assert reviewer.read_bytes() == phone.entry_frames[1].png
    else:
        assert row["review_candidate_point"] is manifest["review_candidate_point"] is None


@pytest.mark.parametrize(("stage", "reason", "with_images", "expected"), [
    ("PRE_PASTE_VERIFICATION", None, True, True),
    ("POST_PASTE_VERIFICATION", "editor_overlap_below_half", True, True),
    ("POST_PASTE_VERIFICATION", None, True, False),
    ("PRE_PASTE_VERIFICATION", "editor_overlap_below_half", False, False),
])
def test_image_capture_scope_and_existing_metrics_callback(tmp_path, stage, reason, with_images, expected):
    screen = screen_for(Image.new("RGB", (360, 760)))
    rows = []
    steps = TurnSteps(None, on_search_geometry=rows.append, on_search_review_frame=partial(save_review_frames, tmp_path))
    steps.record_geometry(geometry(stage=stage, failure_reason=reason), screen=screen if with_images else None,
                          model_input=screen if with_images else None)
    assert len(rows) == 1 and ("frame_manifest" in rows[0]) is expected
    assert (tmp_path / "phone-search" / "frames").exists() is expected


def test_concurrent_identical_frames_keep_their_own_review_and_io_failure_preserves_measurements(tmp_path):
    screen = screen_for(Image.new("RGB", (360, 760)))
    with ThreadPoolExecutor(2) as executor:
        paths = list(executor.map(lambda _: observe(tmp_path, geometry(), screen, screen), range(2)))
    assert paths[0] != paths[1] and all(path.is_file() for path in paths)
    blocked = tmp_path / "file"
    blocked.write_text("existing file")
    rows = []
    steps = TurnSteps(None, on_search_geometry=rows.append, on_search_review_frame=partial(save_review_frames, blocked))
    steps.record_geometry(geometry(), screen=screen, model_input=screen)
    assert rows[0]["frame_archive_status"] == "write_failed" and rows[0]["coverage"] == 0.0
    assert blocked.read_text() == "existing file"


@pytest.mark.parametrize("outcome", ["geometry_conflict", "focus_unconfirmed", "timeout", "accepted"])
def test_configured_search_archives_each_pre_paste_review_against_its_actual_frame(tmp_path, monkeypatch, outcome):
    from models.base import ModelTimeout
    from phone_agent.verification import GOAL_REVIEW
    from test_phone_search_acceptance import start_dashboard
    from test_phone_search_incident import GOAL, MultilineHintPhone
    from test_phone_search_recovery import form_review
    from test_phone_verification import goal_review

    device = MultilineHintPhone("explicit")
    sent = []

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            assert outcome == "accepted" and device.page == "results"
            return goal_review()
        assert request["before_input"]
        sent.append(screen.png)
        if outcome == "timeout":
            raise ModelTimeout("test timeout")
        if outcome == "focus_unconfirmed":
            return form_review(device, before_input=True, focused_search=False, field_bounds=None)
        if outcome == "accepted":
            return form_review(device, before_input=True)
        return form_review(device, before_input=True, field_bounds=dict(left=25, top=5, right=1000, bottom=24))

    guard = Mock()
    guard.review.side_effect = review
    replay = start_dashboard(tmp_path, monkeypatch, device, Mock(), guard, lambda ctrl, _: ctrl.check(), 3,
                             goal=GOAL, prepare_search_replacement=lambda serial: lambda word: device.paste(serial, word))
    assert replay.finished.result(timeout=8)["status"] == ("completed" if outcome == "accepted" else "stopped")
    assert device.calls == (["text", "submit"] if outcome == "accepted" else [])
    folder = tmp_path / "logs" / "phone-search"
    log_file, = folder.glob("*.jsonl")
    records = [json.loads(line) for line in log_file.read_text().splitlines()]
    frames = [row for row in records if row.get("stage") == "PRE_PASTE_VERIFICATION"]
    assert len(frames) == len(sent) > 0
    for row, png in zip(frames, sent, strict=True):
        path = folder / row["frame_manifest"]
        manifest = json.loads(path.read_text())
        assert row["frame_id"] == manifest["frame_id"]
        assert manifest["review_outcome"] == outcome
        assert manifest["android_bounds"] == [53, 51, 1167, 101]
        if outcome in {"timeout", "focus_unconfirmed"}:
            assert manifest["vision_mapped_bounds"] is manifest["vision_raw_bounds"] is None
        else:
            expected = [25, 5, 1000, 24] if outcome == "geometry_conflict" else [53, 51, 1167, 101]
            assert manifest["vision_mapped_bounds"] == expected
        assert (path.parent / "screen.png").read_bytes() == (path.parent / "model-input.png").read_bytes() == png


def test_late_native_conflict_archive_references_the_review_and_separately_sampled_tree(tmp_path):
    from phone_agent.search_visual import GeometryConflict
    from test_phone_search_form_diagnostics import observe
    from test_phone_search_recovery import OpaqueSearchPage, form_review
    from test_phone_ui_tree import editor, tree

    device, guard = OpaqueSearchPage(), Mock()
    guard.review.return_value = form_review(device, before_input=True)
    rows = []
    steps = TurnSteps(None, on_search_geometry=rows.append, on_search_review_frame=partial(save_review_frames, tmp_path))
    form = observe(device, guard, steps)
    assert form.native_receiver is None and len(rows) == 1
    node = tree(editor(bounds="[40,150][270,215]")).nodes[0]
    with pytest.raises(GeometryConflict) as caught:
        form.bind_editor(node)

    original, comparison = rows
    assert caught.value.geometry is comparison and comparison["source"] == "independent_native_binding"
    assert comparison["source_review_frame_id"] == original["frame_id"]
    assert comparison["reported_space"] == original["reported_space"] == "original_pixel"
    assert comparison["reported_rect"] == original["reported_rect"] and comparison["screenshot_to_binding_ms"] >= 0
    base = tmp_path / "phone-search"
    first = base / original["frame_manifest"]
    second = base / comparison["frame_manifest"]
    manifest = json.loads(second.read_text())
    assert manifest["source_review_frame_id"] == original["frame_id"] and manifest["ui_tree_to_screenshot_ms"] is None
    assert "separate" in manifest["android_bounds_source"] and manifest["android_bounds"] == [40, 150, 269, 214]
    assert (first.parent / "model-input.png").read_bytes() == (second.parent / "screen.png").read_bytes() == form.screen.png
    guard.review.assert_called_once()
