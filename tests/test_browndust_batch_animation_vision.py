from pathlib import Path

import pytest
from PIL import Image

from app_automation.apps.browndust2.gacha_batch_animation import BATCH_ANIMATION, classify_batch_animation
from perception.observation import FrameInfo
from perception.text import TextSpan
from perception.types import Box


FIXTURES = Path(__file__).parent / "fixtures"
SKIP = (1742, 381, 1819, 436)
PLAY = (1523, 360, 1620, 457)


def animation(filename="controls.png"):
    image = Image.new("RGB", (1904, 3040), "#26272a")
    with Image.open(FIXTURES / "browndust2-animation" / filename) as controls:
        image.paste(controls, (1440, 325))
    return image


def classify(image, spans=()):
    frame = FrameInfo(width=image.width, height=image.height, captured_at=0, fingerprint="test-frame")
    return classify_batch_animation(image, spans, frame, "test-observer", "test-observer:v1")


@pytest.mark.parametrize("filename", ["controls.png", "controls-light.png"])
def test_fast_forward_requires_both_recorded_controls(filename):
    result = classify(animation(filename))
    assert result.classified_scene == BATCH_ANIMATION
    target, = result.elements
    assert target.key == "batch_animation_skip"
    assert target.bounds.center == (1780, 408)
    assert target.enabled and not target.occluded
    assert [e.region for e in target.evidence] == [target.bounds, Box(left=1523, top=360, right=1620, bottom=457)]


@pytest.mark.parametrize("fault", ["no_skip", "only_play_triangle", "covered_bar", "duplicate", "moved", "dimmed"])
def test_missing_occluded_or_ambiguous_controls_do_not_offer_a_target(fault):
    image = animation()
    if fault == "no_skip":
        image.paste("black", SKIP)
    elif fault == "only_play_triangle":
        triangle = image.crop((1553, 389, 1593, 427))
        image.paste("black", PLAY)
        image.paste(triangle, (1553, 389))
    elif fault == "covered_bar":
        image.paste("black", (1805, 381, 1819, 436))
    elif fault == "duplicate":
        image.paste(image.crop(SKIP), (1650, 481))
    elif fault == "moved":
        skipped = image.crop(SKIP)
        image.paste("black", SKIP)
        image.paste(skipped, (1725, 381))
    elif fault == "dimmed":
        image = image.point(lambda value: int(value * .6))
    assert classify(image) is None


def test_confirmation_text_prevents_animation_match_over_a_dialog():
    dialog = TextSpan(text="确认", score=.99, bounds=Box(left=1010, top=1670, right=1180, bottom=1750))
    assert classify(animation(), [dialog]) is None


def test_black_transition_records_a_blank_strip_with_no_actionable_target():
    result = classify(Image.new("RGB", (1904, 3040)))
    assert result.classified_scene == "unknown"
    marker, = result.elements
    assert marker.key == "batch_animation_controls_blank" and marker.role == "image"
    assert marker.enabled is False and result.controls_at(1780, 408) == []


@pytest.mark.parametrize("fault", ["overexposed", "dim_glyphs", "covered_toolbar"])
def test_uncertain_visibility_does_not_record_a_blank_strip(fault):
    image = animation()
    if fault == "overexposed":
        image = image.point(lambda value: 245 + value // 32)
    elif fault == "dim_glyphs":
        image = image.point(lambda value: value // 12)
    else:
        image.paste("black", (1440, 325, 1870, 488))
        image.paste("white", (800, 600, 1000, 800))
    assert classify(image) is None


@pytest.mark.parametrize("category", ["costume", "equipment"])
def test_recorded_result_has_no_animation_target(category):
    with Image.open(FIXTURES / "browndust2-receipts" / f"{category}.webp") as result:
        assert classify(result) is None


def with_progress(filename):
    image = animation()
    with Image.open(FIXTURES / "browndust2-animation" / filename) as progress:
        image.paste(progress, (635, 2630))
    return image


@pytest.mark.parametrize(("filename", "index", "total"), [
    ("progress-1.png", "1", "5"), ("progress-2.png", "2", "5"), ("progress-3.png", "3", "5"),
    ("progress-2-of-2.png", "2", "2"),
])
def test_recorded_card_index_is_separate_from_the_skip_target(filename, index, total):
    result = classify(with_progress(filename))
    assert result.element("batch_animation_skip").attributes == {}
    progress = result.element("batch_animation_progress")
    assert progress.role == "image" and progress.enabled is False
    assert progress.attributes == {"index": index, "total": total}


@pytest.mark.parametrize("fault", ["two_pointers", "missing_pointer", "off_slot", "no_glow", "broken_row"])
def test_ambiguous_card_order_preserves_only_the_skip_control(fault):
    image = with_progress("progress-1.png")
    pointer = (680, 2753, 737, 2804)
    if fault == "two_pointers":
        image.paste(image.crop(pointer), (801, 2753))
    elif fault == "missing_pointer":
        image.paste("black", pointer)
    elif fault == "off_slot":
        crop = image.crop(pointer)
        image.paste("black", pointer)
        image.paste(crop, (710, 2753))
    elif fault == "no_glow":
        image.paste(image.crop(pointer).convert("L").convert("RGB"), pointer)
    else:
        image.paste("black", (782, 2660, 878, 2753))
    assert [element.key for element in classify(image).elements] == ["batch_animation_skip"]
