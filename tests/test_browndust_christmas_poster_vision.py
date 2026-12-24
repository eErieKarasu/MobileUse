from functools import lru_cache
from io import BytesIO
import json
from pathlib import Path

from PIL import Image, ImageDraw
import pytest

from app_automation.apps.browndust2.gacha_christmas_poster import STARTUP_CHRISTMAS_PREORDER, identify_christmas_poster
from app_automation.apps.browndust2.gacha_startup import StartupRecognizer
from app_automation.apps.browndust2.start_game_lobby import LobbyStartupRecognizer
from perception.observation import Evidence, FrameInfo
from perception.screenshot import Screenshot
from perception.text import TextSpan
from perception.types import Box


_FIXTURES = Path(__file__).parent / "fixtures/browndust2-overlay"


@lru_cache(maxsize=5)
def _recording(step):
    # The shared poster and public menu labels are retained without the account HUD.
    with Image.open(_FIXTURES / "christmas-preorder.webp") as image:
        frame = image.convert("RGB")
    if step is None:
        data = json.loads((_FIXTURES / "christmas-preorder.json").read_text())
    else:
        # The following run had the same poster over an animated lobby. Use the
        # recorded OCR and the lossless exterior pixels covering the entire tap guard.
        directory = _FIXTURES / "christmas-backdrop"
        recording = json.loads((directory / "frames.json").read_text())
        data = recording["frames"][step]
        with Image.open(directory / (step + ".webp")) as patch:
            frame.paste(patch, tuple(recording["crop"]))
    png = BytesIO()
    frame.save(png, format="PNG")
    spans = [TextSpan(text=t, score=s, bounds=Box(left=l, top=y, right=r, bottom=b))
             for t, s, l, y, r, b in data["spans"]]
    return png.getvalue(), tuple(spans)


def christmas_poster_frame(step=None):
    png, spans = _recording(step)
    return Screenshot.from_png(png), list(spans)


def classify(image, spans, recognizer=StartupRecognizer):
    png = BytesIO()
    image.save(png, format="PNG")
    frame = FrameInfo.from_screen(Screenshot.from_png(png.getvalue()))
    home = recognizer().dimmed_home(spans, image.convert("L"))
    background = [Evidence(source="ocr", producer="recording", frame_fingerprint=frame.fingerprint,
                           region=span.bounds, detail=span.text) for span in home]
    return identify_christmas_poster(image, spans, frame, "recording", "recording", background)


@pytest.mark.parametrize("step", [None, "step_011", "step_011_verified", "step_014", "step_016"])
@pytest.mark.parametrize("recognizer", [StartupRecognizer, LobbyStartupRecognizer])
def test_recorded_christmas_poster_exposes_only_the_gutter(recognizer, step):
    frame, spans = christmas_poster_frame(step)
    result = classify(frame.image(), spans, recognizer)
    assert result.classified_scene == STARTUP_CHRISTMAS_PREORDER and result.overlay_state == "present"
    tap, = [item for item in result.elements if item.role == "button"]
    panel = result.element(tap.attributes["owner"])
    assert tap.key == "startup_poster_backdrop"
    x, y = tap.bounds.center
    assert 1700 <= x < 1780 and 1760 <= y < 1840
    assert panel.role == "dialog" and panel.attributes["panel_signature"]
    assert tap.bounds.left > panel.bounds.right
    assert not any(tap.bounds.iou(span.bounds) for span in spans)


@pytest.mark.parametrize("fault", [
    "missing_title", "missing_opt_out", "changed_art", "new_close", "nested_dialog",
    "target_text", "target_icon", "bright_gutter", "bright_lobby", "confirmation",
])
def test_christmas_poster_requires_matching_art_and_an_unoccupied_gutter(fault):
    frame, spans = christmas_poster_frame()
    image = frame.image()
    draw = ImageDraw.Draw(image)
    if fault == "missing_title":
        spans = [span for span in spans if span.text != "CHRISTMAS"]
    elif fault == "missing_opt_out":
        spans = [span for span in spans if span.text != "7天内不再显示"]
    elif fault == "changed_art":
        image.paste(image.crop((380, 565, 1500, 1085)).transpose(Image.Transpose.FLIP_LEFT_RIGHT), (380, 565))
    elif fault == "new_close":
        draw.line((1490, 460, 1530, 500), fill="white", width=8)
        draw.line((1530, 460, 1490, 500), fill="white", width=8)
    elif fault == "nested_dialog":
        draw.rectangle((580, 1220, 1390, 1710), fill=(165, 165, 165))
    elif fault == "target_text":
        spans.append(TextSpan(text="活动", score=.3, bounds=Box(left=1710, top=1770, right=1771, bottom=1830)))
    elif fault == "target_icon":
        draw.ellipse((1750, 1725, 1775, 1750), fill=(48, 42, 40))
    elif fault == "bright_gutter":
        draw.rectangle((1640, 1680, 1840, 1920), fill=(90, 90, 90))
    elif fault == "bright_lobby":
        draw.rectangle((1210, 2820, 1480, 2970), fill=(220, 220, 220))
    else:
        spans.append(TextSpan(text="是否购买？", score=.19, bounds=Box(left=750, top=1200, right=1210, bottom=1290)))
    assert classify(image, spans) is None
