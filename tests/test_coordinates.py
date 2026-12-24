import json

import httpx
import pytest

from models.remote import RemoteVisionModel
from cli.demo import make_decision, make_screen, safe_guard
from mobile.coordinates import convert_coordinates
from core.settings import ModelSettings


def test_normalized_center_maps_to_actual_pixels():
    decision = make_decision(args={"x": 500, "y": 500})
    result = convert_coordinates(decision, make_screen(0), to_pixels=True)
    assert result.move.args.model_dump() == {"x": 450, "y": 300}
    assert decision.move.args.x == 500


def test_normalized_bottom_right_stays_inside_screen():
    result = convert_coordinates(make_decision(args={"x": 1000, "y": 1000}),
                                 make_screen(0), to_pixels=True)
    assert result.move.args.model_dump() == {"x": 899, "y": 599}


def test_out_of_range_normalized_coordinate_rejected():
    with pytest.raises(ValueError, match="0..1000"):
        convert_coordinates(make_decision(args={"x": 1001, "y": 500}), make_screen(0), to_pixels=True)


def test_swipe_conversion_leaves_duration_unchanged():
    result = convert_coordinates(make_decision("swipe", {
        "x1": 0, "y1": 0, "x2": 1000, "y2": 1000, "duration": 500}), make_screen(0), to_pixels=True)
    assert result.move.args.model_dump() == {"x1": 0, "y1": 0, "x2": 899, "y2": 599, "duration": 500}


def test_guard_receives_coordinates_in_its_own_convention(monkeypatch):
    monkeypatch.setenv("TEST_COORDINATE_KEY", "test-only")
    def handler(request):
        payload = json.loads(request.content)
        content = json.loads(payload["messages"][1]["content"][0]["text"])
        assert content["candidate"]["move"]["args"] == {"x": 1000, "y": 1000}
        assert content["screen"]["coordinates"] == "normalized_1000"
        return httpx.Response(200, json={"choices": [{"message": {"content": safe_guard().model_dump_json()},
                                                      "finish_reason": "stop"}]})
    model = RemoteVisionModel(ModelSettings(name="test", api_key_env="TEST_COORDINATE_KEY",
                                            coordinate_space="normalized_1000"),
                              httpx.Client(transport=httpx.MockTransport(handler)))
    reply = model.review(make_screen(0), make_decision(args={"x": 899, "y": 599}), {}, 10)
    assert reply.coordinate_space == "normalized_1000"
    model.close()


def test_guard_distinguishes_native_observation_evidence_from_normalized_candidate(monkeypatch):
    from perception.observation import Evidence, FrameInfo, ScreenObservation, VisualElement
    from perception.types import Box
    screen = make_screen(0)
    box = Box(left=300, top=240, right=601, bottom=361)
    observation = ScreenObservation(frame=FrameInfo.from_screen(screen), observer_id="test-structured-ui",
        scene_id="test.scene", scene_status="known", elements=[VisualElement(id="target", key="claim", bounds=box,
            evidence=[Evidence(source="ui_tree", producer="test-ui", frame_fingerprint=screen.fingerprint, region=box)])])
    monkeypatch.setenv("TEST_COORDINATE_KEY", "test-only")

    def handler(request):
        payload = json.loads(request.content)
        context = json.loads(payload["messages"][1]["content"][0]["text"])
        # Original-pixel endpoints are 899/599, so their central 450/300
        # integer pixels round to 501 in the normalized coordinate system.
        assert context["candidate"]["move"]["args"] == {"x": 501, "y": 501}
        structured = context["workflow"]["observation"]
        assert structured["coordinate_space"] == "original_pixel_xyxy_exclusive"
        assert structured["elements"][0]["bounds"] == box.model_dump()
        assert "original_pixel_xyxy_exclusive" in payload["messages"][0]["content"]
        return httpx.Response(200, json={"choices": [{"message": {"content": safe_guard().model_dump_json()},
                                                      "finish_reason": "stop"}]})

    model = RemoteVisionModel(ModelSettings(name="test", api_key_env="TEST_COORDINATE_KEY", coordinate_space="normalized_1000"),
                              httpx.Client(transport=httpx.MockTransport(handler)))
    try:
        model.review(screen, make_decision(), {"workflow": {"observation": observation.model_dump()}}, 10)
    finally:
        model.close()
