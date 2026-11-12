import io

import pytest
from PIL import Image, ImageDraw

from perception.changes import ChangeAnalyzer
from perception.observation import Evidence, FrameInfo, ObservationError, ScreenObservation, VisualElement
from perception.screenshot import Screenshot
from perception.types import Box
from test_observation import observed


def scene(*, decoration=0, target="Apply", cover=False, size=(320, 200)):
    image = Image.new("RGB", size, "#203040")
    draw = ImageDraw.Draw(image)
    draw.rectangle((220, 120, 300, 180), fill=(decoration, 40, 50))
    draw.rectangle((30, 40, 149, 89), fill="#208050")
    draw.text((40, 55), target, fill="white")
    if cover:
        draw.rectangle((10, 20, 180, 110), fill="white")
    output = io.BytesIO()
    image.save(output, format="PNG")
    return Screenshot.from_png(output.getvalue())


def kinds(report):
    return {event.kind for event in report.events}


def test_motion_outside_target_is_unexplained_not_a_background_permission():
    first, second = scene(decoration=10), scene(decoration=200)
    before, after = [observed(s, text="Apply", enabled=True) for s in (first, second)]
    report = ChangeAnalyzer().analyze(first, second, before, after, target_key="apply")
    assert report.target_status == "stable_evidence"
    assert "unexplained_visual_change" in kinds(report)
    assert report.target_pixel_difference == 0
    assert report.mode == "shadow"
    assert "allow" not in report.model_dump() and "safe" not in report.model_dump()
    assert all("background" not in event.kind for event in report.events)


def test_scoped_uncertainty_change_is_reported_and_target_remains_unresolved():
    from perception.observation import ObservationUncertainty
    first,second=scene(),scene()
    before=observed(first,text="Apply",enabled=True)
    after=observed(second,text="Apply",enabled=True)
    after=after.model_copy(update={"uncertainty_items":[ObservationUncertainty(scope="element",aspect="text",
        element_key="apply",region=None,detail="Label uncertain")]})
    report=ChangeAnalyzer().analyze(first,second,before,after,target_key="apply")
    assert "uncertainty_changed" in kinds(report)
    assert report.target_status=="unresolved"


@pytest.mark.parametrize("property,value", [("text", "Buy"), ("enabled", False),
                                           ("occluded", True), ("attributes", {"cost": "premium"})])
def test_target_semantic_changes_are_reported_even_with_identical_pixels(property, value):
    first, second = scene(), scene()
    before = observed(first, text="Apply", enabled=True, occluded=False, attributes={"cost": "free"})
    after = observed(second, text="Apply", enabled=True, occluded=False, attributes={"cost": "free"})
    element = after.elements[0].model_copy(update={property: value})
    after = after.model_copy(update={"elements": [element]})
    report = ChangeAnalyzer().analyze(first, second, before, after, target_key="apply")
    assert report.target_status == "changed"
    assert any(property in event.changed_fields for event in report.events)


def test_moved_missing_and_appearing_elements_are_distinct():
    first, second = scene(), scene()
    before, after = observed(first), observed(second, bounds=Box(left=40, top=40, right=160, bottom=90))
    report = ChangeAnalyzer().analyze(first, second, before, after, target_key="apply")
    assert "element_moved" in kinds(report) and report.target_status == "changed"
    after = after.model_copy(update={"elements": [after.elements[0].model_copy(update={"key": "another"})]})
    report = ChangeAnalyzer().analyze(first, second, before, after, target_key="apply")
    assert {"element_disappeared", "element_appeared"} <= kinds(report)
    assert report.target_status == "missing"
    assert report.target_pixel_difference == 0


def test_target_coverage_retains_pixel_evidence_when_localisation_is_lost():
    first, second = scene(), scene(cover=True)
    before = observed(first)
    after = ScreenObservation(frame=FrameInfo.from_screen(second), observer_id=before.observer_id)
    report = ChangeAnalyzer().analyze(first, second, before, after, target_key="apply")
    assert report.target_status == "missing"
    assert report.target_pixel_difference > 0.015
    assert {"element_disappeared", "target_pixels_changed"} <= kinds(report)


def test_observed_dialog_is_not_hidden_by_an_unchanged_base_scene():
    first, second = scene(), scene(cover=True)
    before, after = observed(first), observed(second, occluded=True)
    box = Box(left=10, top=20, right=180, bottom=110)
    dialog = VisualElement(id="dialog", key="confirmation", role="dialog", bounds=box,
        evidence=[Evidence(source="ui_tree", producer="fixture-ui-v1", frame_fingerprint=second.fingerprint, region=box)])
    after = after.model_copy(update={"overlay_state": "present", "elements": [*after.elements, dialog]})
    report = ChangeAnalyzer().analyze(first, second, before, after, target_key="apply")
    assert "overlay_observed" in kinds(report)
    assert report.target_status == "changed" and "target_pixels_changed" in kinds(report)


def test_unknown_scene_retains_only_evidence_and_geometry_provider_changes_are_unresolved():
    first, second = scene(), scene()
    before, after = observed(first), observed(second).model_copy(update={"scene_status": "unknown"})
    report = ChangeAnalyzer().analyze(first, second, before, after, target_key="apply")
    assert "scene_evidence_changed" in kinds(report) and report.unresolved
    after = after.model_copy(update={"observer_id": "another-provider"})
    report = ChangeAnalyzer().analyze(first, second, before, after, target_key="apply")
    assert "provider_changed" in kinds(report) and report.target_status == "unresolved"
    third = scene(size=(640, 400))
    third_obs = observed(third)
    report = ChangeAnalyzer().analyze(first, third, before, third_obs, target_key="apply")
    assert kinds(report) == {"geometry_changed"} and report.target_status == "unresolved"


def test_frame_provenance_order_and_target_association_are_checked():
    first, second = scene(), scene()
    before, after = observed(first), observed(second)
    with pytest.raises(ObservationError):
        ChangeAnalyzer().analyze(first, second, before, before, target_key="apply")
    with pytest.raises(ObservationError, match="out of order"):
        ChangeAnalyzer().analyze(second, first, after, before)
    report = ChangeAnalyzer().analyze(first, second, before, after, target_key="apply",
                                      target_bounds=Box(left=200, top=120, right=300, bottom=180))
    assert report.target_status == "unresolved"
    assert any("bounds" in reason for reason in report.unresolved)


def test_pixel_only_provider_cannot_claim_semantic_target_stability():
    from perception.observation import PixelObserver
    first, second = scene(), scene(target="Buy")
    provider = PixelObserver()
    report = ChangeAnalyzer().analyze(first, second, provider.observe(first), provider.observe(second),
                                      target_bounds=Box(left=30, top=40, right=150, bottom=90))
    assert report.target_status == "unresolved"
    assert "target_pixels_changed" in kinds(report)
