import io

import pytest
from PIL import Image, ImageDraw

from cli.demo import DemoRuntime, make_decision, safe_guard
from perception.screenshot import Screenshot
from core.settings import Limits
from test_loop import ScriptModel, run


def scene(background=0, target="CLAIM", overlay=None, shift=0):
    image = Image.new("RGB", (900, 600), "#142030")
    draw = ImageDraw.Draw(image)
    draw.rectangle((10, 10, 180, 160), fill=(background, 30, 60))
    draw.rectangle((400 + shift, 270, 500 + shift, 330), fill="#208050")
    draw.text((416 + shift, 291), target, fill="white")
    if overlay:
        draw.rectangle(overlay, fill="red")
    out = io.BytesIO()
    image.save(out, format="PNG")
    return Screenshot.from_png(out.getvalue())


class Frames(DemoRuntime):
    def __init__(self, frames):
        super().__init__()
        self.frames = list(frames)

    def screenshot(self):
        return self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]


def bounded_tap():
    return make_decision(target_bounds={"left": 400, "top": 270, "right": 500, "bottom": 330})


def test_background_exception_requires_guard_and_full_target(tmp_path):
    first, second, final = scene(10), scene(100), scene(200)
    class Reviewer(ScriptModel):
        def review(self, screen, decision, context, timeout):
            if decision.move.action == "tap":
                assert screen.fingerprint == second.fingerprint
                assert context["_reference_screen"].fingerprint == first.fingerprint
            return super().review(screen, decision, context, timeout)
    model = Reviewer([bounded_tap(), make_decision("finish")], safe_guard(background_only_change=True))
    result, events, device = run(tmp_path, device=Frames([first, second, final]), model=model)
    assert result["status"] == "completed" and len(device.actions) == 1
    assert any(e["event"] == "background_motion_accepted" for e in events)


@pytest.mark.parametrize("changed", [scene(100, target="BUY"), scene(100, shift=10),
                                     scene(100, overlay=(410, 280, 490, 320))])
def test_changed_text_moved_button_and_occlusion_never_click(tmp_path, changed):
    model = ScriptModel([bounded_tap()], safe_guard(background_only_change=True))
    result, _, device = run(tmp_path, device=Frames([scene(10), scene(100), changed]),
                            model=model, limits=Limits(max_replans=0))
    assert not device.actions and result["status"] == "stopped"


def test_new_popup_elsewhere_after_guard_is_rejected(tmp_path):
    model = ScriptModel([bounded_tap()], safe_guard(background_only_change=True))
    final = scene(200, overlay=(600, 300, 850, 550))
    result, _, device = run(tmp_path, device=Frames([scene(10), scene(100), final]),
                            model=model, limits=Limits(max_replans=0))
    assert not device.actions and "outside background motion" in result["reason"]


def test_background_motion_does_not_override_guard_risk(tmp_path):
    verdict = safe_guard(background_only_change=True, risks=["purchase"], allow=False)
    result, _, device = run(tmp_path, device=Frames([scene(10), scene(100)]),
                            model=ScriptModel([bounded_tap()], verdict))
    assert not device.actions and "guard rejected" in result["reason"]


def test_background_motion_without_semantic_confirmation_stops(tmp_path):
    result, _, device = run(tmp_path, device=Frames([scene(10), scene(100), scene(200)]),
                            model=ScriptModel([bounded_tap()]), limits=Limits(max_replans=0))
    assert not device.actions and result["status"] == "stopped"


def nearby_background(value, *, text="CLAIM", popup=False):
    image = scene(target=text).image()
    draw = ImageDraw.Draw(image)
    # Animation next to the full button, inside the old padded target check.
    draw.rectangle((384, 270, 398, 330), fill=(value, 30, 60))
    if popup:
        # New small overlay near the opposite edge; downsampling alone can miss it.
        draw.rectangle((503, 280, 513, 295), fill="white")
    out = io.BytesIO()
    image.save(out, format="PNG")
    return Screenshot.from_png(out.getvalue())


def test_nearby_animation_is_reviewed_and_allowed_without_changing_threshold(tmp_path):
    first, second, final = [nearby_background(v) for v in (10, 100, 200)]
    bounds = bounded_tap().target_bounds
    assert first.target_difference(second, bounds) > Limits().pre_action_change_threshold
    assert first.target_difference(second, bounds, include_context=False) == 0
    class Reviewer(ScriptModel):
        reviewed = False
        def review(self, screen, decision, context, timeout):
            if decision.move.action == "tap":
                assert screen.fingerprint == second.fingerprint
                assert context["_reference_screen"].fingerprint == first.fingerprint
                self.reviewed = True
            return super().review(screen, decision, context, timeout)
    model = Reviewer([bounded_tap(), make_decision("finish")], safe_guard(background_only_change=True))
    result, events, device = run(tmp_path, device=Frames([first, second, final]), model=model)
    assert model.reviewed and result["status"] == "completed" and len(device.actions) == 1
    recheck = next(e for e in events if e["event"] == "screen_recheck")
    assert recheck["target_difference"] == 0 and recheck["background_exception"]


@pytest.mark.parametrize("verdict", [safe_guard(background_only_change=False),
                                    safe_guard(background_only_change=True, same_page=False),
                                    safe_guard(background_only_change=True, target_unchanged=False),
                                    safe_guard(background_only_change=True, allow=False),
                                    safe_guard(background_only_change=True, resource="premium")])
def test_nearby_animation_requires_full_semantic_and_resource_approval(tmp_path, verdict):
    result, _, device = run(tmp_path, device=Frames([nearby_background(v) for v in (10, 100, 200)]),
                            model=ScriptModel([bounded_tap()], verdict), limits=Limits(max_replans=0))
    assert result["status"] == "stopped" and not device.actions


def test_new_small_overlay_near_target_after_review_is_blocked(tmp_path):
    model = ScriptModel([bounded_tap()], safe_guard(background_only_change=True))
    result, _, device = run(tmp_path, device=Frames([nearby_background(10), nearby_background(100),
                                                    nearby_background(200, popup=True)]),
                            model=model, limits=Limits(max_replans=0))
    assert not device.actions and "outside background motion" in result["reason"]


@pytest.mark.parametrize("phase", ["before_guard", "after_guard"])
def test_free_label_becomes_price_even_if_guard_mistakenly_approves(tmp_path, phase):
    first = nearby_background(10, text="FREE")
    second = nearby_background(100, text="200" if phase == "before_guard" else "FREE")
    final = nearby_background(200, text="200")
    model = ScriptModel([bounded_tap()], safe_guard(background_only_change=True))
    result, _, device = run(tmp_path, device=Frames([first, second, final]),
                            model=model, limits=Limits(max_replans=0))
    assert not device.actions and "Complete target changed" in result["reason"]


def test_motion_in_target_is_never_masked_as_background(tmp_path):
    frames = [scene(10), scene(100, overlay=(405, 275, 490, 325)),
              scene(200, overlay=(410, 280, 490, 320))]
    model = ScriptModel([bounded_tap()], safe_guard(background_only_change=True))
    result, _, device = run(tmp_path, device=Frames(frames), model=model, limits=Limits(max_replans=0))
    assert not device.actions and "Complete target changed" in result["reason"]
