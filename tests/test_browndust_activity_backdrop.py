"""Use the recorded login activity with its X removed to exercise outside dismissal."""
import pytest

from app_automation.apps.browndust2.gacha_backdrop import STARTUP_ACTIVITY_BACKDROP
from app_automation.apps.browndust2.gacha_startup import STARTUP_OVERLAY, StartupRecognizer
from app_automation.apps.browndust2.start_game import StartGameWorkflow
from perception.screenshot import Screenshot
from perception.text import TextSpan
from perception.types import Box
from tasks.workflow import WorkflowScreenChanged
from test_browndust_overlay import CLOSE_PATCH, _png, overlay_frame
from test_browndust_start_game import AlreadyOpenGame, start


def activity():
    screen, spans = overlay_frame()
    image = screen.image()
    image.paste((64, 64, 64), CLOSE_PATCH)
    return image, spans


def test_start_game_uses_empty_margin_on_activity_without_x(tmp_path, monkeypatch):
    class Popup(AlreadyOpenGame):
        def screenshot(self):
            if self.phase == "activity":
                image, spans = activity()
                image.paste("black", (1644, 1704, 1836, 1896))
                screen = Screenshot.from_png(_png(image))
                self.text[screen.fingerprint] = spans
                return screen
            return super().screenshot()

        def tap(self, x, y):
            if self.phase == "activity":
                assert 1700 <= x < 1780 and 1760 <= y < 1840
                self.inputs.append(("dismiss", "activity"))
                self.phase = "home"
                return
            super().tap(x, y)

    ui = Popup("activity")
    result, = start(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    assert ui.inputs == [("launch", "com.neowizgames.game.browndust2"), ("dismiss", "activity")]


@pytest.mark.parametrize("fault", ["occupied_margin", "nested", "payment", "permission", "detached_x", "missing_title"])
def test_backdrop_requires_clear_margin_and_unambiguous_activity(fault):
    image, spans = activity()
    if fault == "occupied_margin":
        # Bright controls in both gutters at each viable height.
        for x in (160, 1740):
            for y in (1800, 1520, 1240, 2020):
                image.paste("white", (x, y, x + 8, y + 8))
    elif fault == "nested":
        image.paste((190, 190, 190), (560, 1140, 1360, 1740))
    elif fault in {"payment", "permission"}:
        spans.append(TextSpan(text="充值" if fault == "payment" else "允许此应用访问您的照片",
                              score=.3, bounds=Box(left=750, top=825, right=1250, bottom=930)))
    elif fault == "detached_x":
        original, _ = overlay_frame()
        image.paste(original.image().crop(CLOSE_PATCH), (750, 1010))
    else:
        spans = [s for s in spans if s.text in {"抽抽乐", "活动", "返回战场"}]

    screen = Screenshot.from_png(_png(image))
    assert StartupRecognizer().classify(screen, spans, "test", "replay") is None


@pytest.mark.parametrize("has_close", [False, True])
@pytest.mark.parametrize("prompt", ["支付确认", "是否消耗钻石购买？", "允许此应用访问您的照片"])
def test_protected_prompt_anywhere_on_activity_prevents_dismissal(has_close, prompt):
    screen, spans = overlay_frame()
    if not has_close:
        image, spans = activity()
        screen = Screenshot.from_png(_png(image))
    spans.append(TextSpan(text=prompt, score=.3, bounds=Box(left=750, top=825, right=1250, bottom=930)))
    assert StartupRecognizer().classify(screen, spans, "test", "replay") is None


def test_informational_update_and_price_notice_keeps_its_owned_x():
    screen, spans = overlay_frame()
    spans.append(TextSpan(text="版本更新后活动礼包价格调整为￥30", score=.99,
                          bounds=Box(left=750, top=825, right=1250, bottom=930)))
    observation = StartupRecognizer().classify(screen, spans, "test", "replay")
    assert observation.classified_scene == STARTUP_OVERLAY
    assert observation.element("startup_close").enabled


def test_activity_skips_gutter_with_ocr_or_control_edges():
    image, spans = activity()
    screen = Screenshot.from_png(_png(image))
    recognizer = StartupRecognizer()
    flow = StartGameWorkflow(recognizer)
    first = recognizer.classify(screen, spans, "test", "replay")
    decision = flow.propose_local(first)
    x, y = 1740, 1800
    spans.append(TextSpan(text="按钮", score=.31, bounds=Box(left=x, top=y, right=x + 24, bottom=y + 24)))
    observation = recognizer.classify(screen, spans, "test", "replay")
    assert observation and observation.classified_scene == STARTUP_ACTIVITY_BACKDROP
    target = observation.element("startup_poster_backdrop")
    assert target.bounds.center != (1739, 1799)
    assert all(not span.bounds.iou(target.bounds) for span in spans)
    assert not observation.element("startup_panel").bounds.iou(target.bounds)
    with pytest.raises(WorkflowScreenChanged):
        flow.validate_candidate(observation, decision)
    relocated = flow.propose_local(observation)
    assert (relocated.move.args.x, relocated.move.args.y) == target.bounds.center
    flow.validate_candidate(observation, relocated)
