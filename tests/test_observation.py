import io

import pytest
from PIL import Image
from pydantic import ValidationError

from perception.observation import (CoordinateTransform, Evidence, FrameInfo, ObservationError,
                                    ScreenObservation, VisualElement)
from perception.screenshot import Screenshot
from perception.types import Box


def frame(color="black", size=(320, 200)):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format="PNG")
    return Screenshot.from_png(output.getvalue())


def observed(screen, *, key="apply", bounds=None, **properties):
    box = bounds or Box(left=30, top=40, right=150, bottom=90)
    evidence = Evidence(source="ui_tree", producer="fixture-ui-v1",
                        frame_fingerprint=screen.fingerprint, region=box)
    return ScreenObservation(frame=FrameInfo.from_screen(screen), observer_id="fixture-ui-v1",
        scene_id="settings.panel", scene_status="known", overlay_state="not_observed",
        elements=[VisualElement(id="frame-element", key=key, bounds=box, evidence=[evidence], **properties)])


def test_observation_accepts_application_defined_scenes_and_multi_source_evidence():
    screen = frame()
    observation = observed(screen, text="Apply", enabled=True, role="button")
    element = observation.element("apply")
    combined = element.model_copy(update={"evidence": [*element.evidence,
        Evidence(source="ocr", producer="fixture-ocr-v1", frame_fingerprint=screen.fingerprint,
                 region=element.bounds, detail="Apply", score=0.95)]})
    observation = observation.model_copy(update={"elements": [combined]})
    observation.validate_for(screen)
    assert observation.classified_scene == "settings.panel"
    assert {e.source for e in observation.element("apply").evidence} == {"ui_tree", "ocr"}


@pytest.mark.parametrize("fault", ["old_frame", "old_evidence", "outside", "duplicate", "bypassed_box"])
def test_observation_rejects_cross_frame_and_ambiguous_targets(fault):
    first, second = frame(), frame("white")
    observation = observed(first)
    if fault == "old_frame":
        with pytest.raises(ObservationError, match="exact current frame"):
            observation.validate_for(second)
        return
    element = observation.elements[0]
    if fault == "old_evidence":
        observation = observation.model_copy(update={"frame": FrameInfo.from_screen(second)})
    elif fault == "outside":
        element = element.model_copy(update={"bounds": Box(left=30, top=40, right=400, bottom=90)})
        observation = observation.model_copy(update={"elements": [element]})
    elif fault == "duplicate":
        observation = observation.model_copy(update={"elements": [element, element]})
    else:
        box = element.bounds.model_copy(update={"left": 200, "right": 20})
        element = element.model_copy(update={"bounds": box})
        observation = observation.model_copy(update={"elements": [element]})
    with pytest.raises(ObservationError):
        observation.validate_for(second if fault == "old_evidence" else first)


def test_identical_pixels_do_not_allow_reusing_an_old_capture_timestamp():
    first = frame()
    second = Screenshot.from_png(first.png)
    assert first.fingerprint == second.fingerprint
    with pytest.raises(ObservationError):
        observed(first).validate_for(second)


@pytest.mark.parametrize(("width", "shift", "accepted"), [(11, 1, False), (120, 2, True), (1200, 13, False)])
def test_visual_drift_budget_depends_on_control_size_and_is_capped(width, shift, accepted):
    original = Box(left=20, top=20, right=20 + width, bottom=140)
    latest = original.model_copy(update={"left": original.left + shift, "right": original.right + shift})
    assert original.supports_same_input(latest, (original.center,)) is accepted


def test_repeated_label_in_another_part_of_the_control_does_not_explain_drift():
    first = observed(frame()).elements[0]
    left = Box(left=32, top=45, right=62, bottom=75)
    evidence = first.evidence[0].model_copy(update={"source": "ocr", "detail": "Apply", "region": left})
    first = first.model_copy(update={"evidence": [evidence]})
    other_label = Box(left=104, top=45, right=134, bottom=75)
    second = first.model_copy(update={"bounds": first.bounds.model_copy(update={"left": 31}),
                                      "evidence": [evidence.model_copy(update={"region": other_label})]})
    assert "visual evidence moved" in first.input_mismatch(second, (first.bounds.center,))


def test_explicit_crop_resize_mapping_returns_original_exclusive_pixels():
    screen = frame(size=(1000, 600))
    transform = CoordinateTransform(view_width=400, view_height=200,
        viewport=Box(left=100, top=50, right=900, bottom=450))
    result = transform.to_original(Box(left=10, top=20, right=100, bottom=80), FrameInfo.from_screen(screen))
    assert result == Box(left=120, top=90, right=300, bottom=210)
    with pytest.raises(ObservationError):
        transform.to_original(Box(left=0, top=0, right=401, bottom=100), FrameInfo.from_screen(screen))


def test_unknown_hypothesis_can_retain_targets_without_becoming_known():
    screen = frame()
    observation = observed(screen).model_copy(update={"scene_status": "unknown"})
    observation.validate_for(screen)
    assert observation.classified_scene == "unknown"
    assert observation.element("apply").key == "apply"
    with pytest.raises(ValidationError):
        ScreenObservation(frame=FrameInfo.from_screen(screen), observer_id="fixture", scene_status="known")
