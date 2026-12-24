"""Y700 replay of the foreground login popup that stopped the run on round 18."""
from functools import lru_cache
from io import BytesIO
import json
from pathlib import Path

from PIL import Image, ImageDraw
import pytest

from app_automation.apps.browndust2.gacha_batch import BatchFreeDrawWorkflow, BatchGachaObserver
from app_automation.apps.browndust2.gacha_overlay import different_panel_art
from app_automation.apps.browndust2.gacha_startup import STARTUP_OVERLAY
from perception.screenshot import Screenshot
from perception.text import TextSpan
from perception.types import Box
from tasks.workflow import WorkflowViolation
from test_browndust_batch_gacha import BatchUI, LifecycleUI, run


FIXTURE = Path(__file__).parent / "fixtures" / "browndust2-overlay"
PANEL = (304, 480, 1600, 2480)
CLOSE_PATCH = (1450, 495, 1560, 600)
EXPECTED_TAP = (1508, 548)


def _png(image):
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@lru_cache(maxsize=1)
def _recording():
    with Image.open(FIXTURE / "step_018.webp") as image:
        png = _png(image.convert("RGB"))
    recorded = json.loads((FIXTURE / "step_018.json").read_text(encoding="utf-8"))
    spans = tuple(TextSpan(text=text, score=score, bounds=Box(left=x, top=y, right=r, bottom=b))
                  for text, score, x, y, r, b in recorded["spans"])
    return png, spans


def overlay_frame():
    """Native coordinates, original X pixels and OCR, with the account HUD removed."""
    png, spans = _recording()
    return Screenshot.from_png(png), list(spans)


@pytest.fixture
def workflow():
    ui = BatchUI()
    observer = BatchGachaObserver(ui)

    def observe(screen, spans):
        ui.text[screen.fingerprint] = spans
        return observer.observe(screen)

    return BatchFreeDrawWorkflow(observer, set()), observe


def test_round_18_offer_exposes_only_the_owned_close(workflow):
    flow, observe = workflow
    observation = observe(*overlay_frame())
    assert observation.classified_scene == STARTUP_OVERLAY
    assert observation.overlay_state == "present"
    assert [element.key for element in observation.elements if element.role == "button"] == ["startup_close"]
    close = observation.element("startup_close")
    panel = observation.element(close.attributes["owner"])
    assert panel.role == "dialog" and panel.attributes["panel_signature"]
    assert close.enabled and not close.occluded
    assert close.bounds.center == EXPECTED_TAP
    decision = flow.propose_local(observation)
    assert flow.node.id == "startup_close_overlay" and decision.move.action == "tap"
    flow.validate_candidate(observe(*overlay_frame()), decision)


def test_owned_close_follows_panel_without_event_title_or_calendar(workflow):
    flow, observe = workflow
    screen, spans = overlay_frame()
    original_decision = flow.propose_local(observe(screen, spans))
    image = screen.image()
    panel = image.crop(PANEL)
    dx, dy = 32, 24
    image.paste((22, 22, 22), PANEL)
    image.paste(panel, (PANEL[0] + dx, PANEL[1] + dy))
    moved = Screenshot.from_png(_png(image))
    background = [span for span in spans if span.text in {"抽抽乐", "活动", "返回战场"}]
    assert len(background) == 3
    observation = observe(moved, background)
    assert observation.classified_scene == STARTUP_OVERLAY
    assert observation.element("startup_close").bounds.center == (EXPECTED_TAP[0] + dx, EXPECTED_TAP[1] + dy)
    with pytest.raises(WorkflowViolation):
        flow.validate_candidate(observation, original_decision)
    moved_decision = flow.propose_local(observation)
    assert moved_decision.move.action == "tap"
    flow.validate_candidate(observe(Screenshot.from_png(moved.png), background), moved_decision)


@pytest.mark.parametrize("variant", [
    "detached_x", "two_close_buttons", "nested_panel", "missing_x", "bright_home", "confirmation",
])
def test_uncertain_or_protected_foreground_never_exposes_close(workflow, variant):
    flow, observe = workflow
    screen, spans = overlay_frame()
    decision = flow.propose_local(observe(screen, spans))
    image = screen.image()
    glyph = image.crop(CLOSE_PATCH)
    if variant == "detached_x":
        image.paste((22, 22, 22), PANEL)
        image.paste(glyph, CLOSE_PATCH)
    elif variant == "two_close_buttons":
        image.paste(glyph, (750, 1010))
    elif variant == "nested_panel":
        image.paste((190, 190, 190), (560, 1140, 1360, 1740))
    elif variant == "missing_x":
        image.paste((64, 64, 64), CLOSE_PATCH)
    elif variant == "bright_home":
        image.paste((210, 210, 210), (1210, 2820, 1480, 2970))
    else:
        spans.append(TextSpan(text="是否消耗钻石购买?", score=.15,
                              bounds=Box(left=800, top=1430, right=1230, bottom=1490)))
    changed = observe(Screenshot.from_png(_png(image)), spans)
    assert all(element.key != "startup_close" for element in changed.elements)
    with pytest.raises(WorkflowViolation):
        flow.validate_candidate(changed, decision)


def test_same_x_on_different_foreground_rejects_old_decision(workflow):
    flow, observe = workflow
    screen, spans = overlay_frame()
    original = observe(screen, spans)
    decision = flow.propose_local(original)
    image = screen.image()
    interior = (450, 660, 1440, 2360)
    image.paste(image.crop(interior).transpose(Image.Transpose.FLIP_LEFT_RIGHT), interior)
    changed = observe(Screenshot.from_png(_png(image)), spans)
    assert changed.classified_scene == STARTUP_OVERLAY
    assert original.element("startup_close").bounds == changed.element("startup_close").bounds
    assert different_panel_art(original.element("startup_panel").attributes["panel_signature"],
                               changed.element("startup_panel").attributes["panel_signature"])
    with pytest.raises(WorkflowViolation, match="弹窗已改变"):
        flow.validate_candidate(changed, decision)


@pytest.mark.parametrize("fringe", [(1580, 1200, 1648, 1224), (700, 432, 724, 510)])
def test_close_survives_animation_extending_the_detected_panel_edge(workflow, fringe):
    flow, observe = workflow
    screen, spans = overlay_frame()
    original = observe(screen, spans)
    decision = flow.propose_local(original)
    image = screen.image()
    ImageDraw.Draw(image).rectangle(fringe, fill=(186, 177, 152))
    current = observe(Screenshot.from_png(_png(image)), spans)
    before, after = (frame.element("startup_panel") for frame in (original, current))
    assert not before.bounds.supports_same_input(after.bounds)
    assert original.element("startup_close").bounds == current.element("startup_close").bounds
    assert not different_panel_art(before.attributes["panel_signature"], after.attributes["panel_signature"])
    flow.validate_candidate(current, decision)


def test_a_localized_or_uncertain_art_change_is_not_a_replacement():
    signature = bytes([128] * (8 * 8 * 3))
    highlight = bytes([224] * (8 * 3)) + signature[8 * 3:]
    assert not different_panel_art(signature.hex(), highlight.hex())
    assert not different_panel_art(signature.hex(), "")


@pytest.mark.parametrize(("gains", "offsets"), [
    ((1, 1, 1), (52, 52, 52)),
    ((.85, .85, .85), (0, 0, 0)),
    ((1.25, .75, 1.1), (10, -30, 55)),
], ids=["brighten_with_clipping", "dim", "color_tint"])
def test_uniform_lighting_change_after_dispatch_waits_for_the_same_panel(workflow, gains, offsets):
    flow, observe = workflow
    screen, spans = overlay_frame()
    original = observe(screen, spans)
    decision = flow.propose_local(original)
    flow.action_executed(decision)
    image = screen.image()
    box = original.element("startup_panel").bounds
    rectangle = (box.left, box.top, box.right, box.bottom)
    artwork = image.crop(rectangle)
    curves = [max(0, min(255, round(v * gain + offset)))
              for gain, offset in zip(gains, offsets) for v in range(256)]
    image.paste(artwork.point(curves), rectangle)
    image.paste(screen.image().crop(CLOSE_PATCH), CLOSE_PATCH)
    current = observe(Screenshot.from_png(_png(image)), spans)
    assert current.classified_scene == original.classified_scene
    assert not different_panel_art(original.element("startup_panel").attributes["panel_signature"],
                                   current.element("startup_panel").attributes["panel_signature"])
    assert flow.propose_local(current).move.action == "wait"
    assert flow.visits == {"startup_close_overlay": 1}


def test_same_panel_after_dispatch_waits_without_a_second_tap(workflow):
    flow, observe = workflow
    screen, spans = overlay_frame()
    original = observe(screen, spans)
    decision = flow.propose_local(original)
    image = screen.image()
    animated_area = (570, 920, 1340, 1300)
    image.paste(image.crop(animated_area).point(lambda value: min(255, value + 4)), animated_area)
    animated = observe(Screenshot.from_png(_png(image)), spans)
    assert animated.element("startup_panel").attributes != original.element("startup_panel").attributes
    flow.validate_candidate(animated, decision)
    flow.action_executed(decision)
    after_close = flow.propose_local(animated)
    assert after_close.move.action == "wait" and flow.last_effect.status == "no_effect"
    assert flow.pending.node.id == "startup_close_overlay"
    assert flow.visits["startup_close_overlay"] == 1


@pytest.mark.parametrize("popup_closes", [True, False], ids=["returned_home", "popup_remains"])
def test_round_18_run_dispatches_close_once_and_checks_effect(tmp_path, monkeypatch, popup_closes):
    class Round18UI(LifecycleUI):
        def screenshot(self):
            if self.phase == "overlay":
                screen, spans = overlay_frame()
                self.text[screen.fingerprint] = spans
                return screen
            return super().screenshot()

        def tap(self, x, y):
            if self.phase == "overlay":
                assert (x, y) == EXPECTED_TAP
                self.inputs.append(("navigate", self.phase))
                if popup_closes:
                    self.phase = "home"
                return
            return super().tap(x, y)

    ui = Round18UI()
    ui.phase = "overlay"
    ui.remaining = [0, 0]
    result = run(tmp_path, monkeypatch, ui)
    assert result["workflow"]["visits"]["startup_close_overlay"] == 1
    if popup_closes:
        assert result["status"] == "completed", result["reason"]
        assert ui.inputs == [("navigate", "overlay"), ("navigate", "home"), ("switch", 1)]
    else:
        assert result["status"] == "stopped" and "尚未确认原弹窗已关闭" in result["reason"]
        assert result["workflow"]["effect"]["status"] == "no_effect"
        assert ui.inputs == [("navigate", "overlay")]
