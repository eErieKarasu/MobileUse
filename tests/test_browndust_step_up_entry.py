"""Replay the stopped Y700 STEP UP screen and challenge its free-entry evidence."""
from functools import lru_cache
from io import BytesIO
import json
from pathlib import Path

from PIL import Image
import pytest

from app_automation.apps.browndust2.gacha_batch import CATEGORY_PAGE, BatchFreeDrawWorkflow, BatchGachaObserver
from perception.observation import FrameInfo
from perception.screenshot import Screenshot
from perception.text import TextResult, TextSpan
from perception.types import Box
from tasks.workflow import WorkflowViolation


FIXTURES = Path(__file__).parent / "fixtures" / "browndust2-step-up"
FREE_BUTTON = Box(left=223, top=2810, right=601, bottom=2925)
PAID_BUTTON = Box(left=768, top=2435, right=1150, bottom=2585)


def _png(image):
    out = BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


@lru_cache(maxsize=1)
def _recording():
    # Unmodified RGB crops at native coordinates; source hash and all full-frame
    # OCR spans were captured before unrelated background pixels were removed.
    with Image.open(FIXTURES / "step_017.webp") as image:
        png = _png(image)
    meta = json.loads((FIXTURES / "step_017.json").read_text(encoding="utf-8"))
    spans = tuple(
        TextSpan(text=text, score=score, bounds=Box(left=left, top=top, right=right, bottom=bottom))
        for text, score, left, top, right, bottom in meta["spans_text_confidence_xyxy"]
    )
    return png, spans


def step_up_frame():
    png, spans = _recording()
    return Screenshot.from_png(png), list(spans)


def empty_step_up_frame():
    screen, spans = step_up_frame()
    image = screen.image()
    image.paste((20, 20, 20), (220, 2798, 613, 2929))
    return Screenshot.from_png(_png(image)), [span for span in spans if not span.bounds.iou(FREE_BUTTON)]


class RecordedText:
    fingerprint = "recorded-y700-182614-step017"

    def __init__(self, spans):
        self.spans = spans

    def recognize(self, screen, timeout):
        return TextResult(frame=FrameInfo.from_screen(screen), producer=self.fingerprint,
                          spans=self.spans, elapsed_ms=0)


def test_recorded_step_up_opens_the_free_footer_directly():
    screen, spans = step_up_frame()
    observer = BatchGachaObserver(RecordedText(spans))
    observation = observer.observe(screen)
    assert observation.classified_scene == CATEGORY_PAGE
    facts = observation.element("batch_category").attributes
    assert (facts["category"], facts["entry"]) == ("costume", "available")
    entry = observation.element("batch_entry")
    assert entry.bounds == FREE_BUTTON
    assert any(item.detail == "所有免费抽抽乐" and item.frame_fingerprint == screen.fingerprint
               for item in entry.evidence)
    assert all(element.bounds.iou(PAID_BUTTON) == 0
               for element in observation.elements if element.role == "button")
    assert all(element.key != "batch_balance" for element in observation.elements)
    flow = BatchFreeDrawWorkflow(observer, {"抽取所有免费卡池"})
    decision = flow.propose_local(observation)
    assert decision.move.action == "tap" and flow.target_key == "batch_entry"
    assert (decision.move.args.x, decision.move.args.y) == FREE_BUTTON.center
    assert flow.goal_fields(decision, observation)["cost"]["draw_count"] == 0


def test_local_ocr_reads_both_buttons_on_preserved_pixels():
    pytest.importorskip("rapidocr")
    from perception.rapid_text import RapidOcrTextBackend

    screen, _ = step_up_frame()
    backend = RapidOcrTextBackend()
    observation = BatchGachaObserver(backend).observe(screen)
    assert observation.element("batch_entry").bounds == FREE_BUTTON
    assert not any(item.bounds.iou(PAID_BUTTON) for item in observation.elements if item.role == "button")
    assert any(span.text == "STEP1抽抽乐" and span.bounds.iou(PAID_BUTTON)
               for span in backend.recognize(screen, 3).spans)


def test_stopped_free_five_confirmation_replays_through_run_tasks(tmp_path, monkeypatch):
    pytest.importorskip("rapidocr")
    from perception.rapid_text import RapidOcrTextBackend
    from test_browndust_batch_gacha import BatchUI, run

    # Native header, paid HUD and entire modal from the 17:00 Y700 stop.
    # step_014.png SHA256 ba3d112e099bb7a88e658cd54733de31401312d207d68ae4283a079519f3c11e.
    with Image.open(FIXTURES / "step_014_confirm.webp") as image:
        confirm_png = _png(image)
    category, _ = step_up_frame()
    recorded = {category.fingerprint, Screenshot.from_png(confirm_png).fingerprint}
    backend = RapidOcrTextBackend()

    class ReplayUI(BatchUI):
        def screenshot(self):
            if self.category == 0 and self.remaining[0]:
                if self.phase == "category":
                    return Screenshot.from_png(category.png)
                if self.phase == "confirm":
                    return Screenshot.from_png(confirm_png)
            return super().screenshot()

        def recognize(self, screen, timeout):
            if screen.fingerprint in recorded:
                return backend.recognize(screen, timeout)
            return super().recognize(screen, timeout)

        def recognize_region(self, screen, bounds, timeout):
            return backend.recognize_region(screen, bounds, timeout)

    ui = ReplayUI((5, 1), fault="paid_only")
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    assert ui.inputs.count(("commit", 0)) == ui.inputs.count(("commit", 1)) == 1
    workflow = result["workflow"]
    assert workflow["balance_before"] == workflow["balance_after"] == {"paid": "0"}
    assert workflow["submissions"]["costume"]["count"] == 5
    assert all(item["receipt"] for item in workflow["submissions"].values())
    assert not workflow["pending_submission"]


def test_direct_entry_does_not_depend_on_a_thumbnail_or_the_paid_price():
    screen, spans = step_up_frame()
    spans = [span for span in spans if not 2135 <= span.bounds.top < 2318 and not span.bounds.iou(PAID_BUTTON)]
    observer = BatchGachaObserver(RecordedText(spans))
    flow = BatchFreeDrawWorkflow(observer, {"抽取所有免费卡池"})
    decision = flow.propose_local(observer.observe(screen))
    assert decision.move.action == "tap" and flow.target_key == "batch_entry"
    assert (decision.move.args.x, decision.move.args.y) == FREE_BUTTON.center


def test_recheck_rejects_a_free_button_for_a_different_category_at_the_same_position():
    from test_browndust_batch_gacha import BatchUI

    screen, spans = step_up_frame()
    observer = BatchGachaObserver(RecordedText(spans))
    flow = BatchFreeDrawWorkflow(observer, {"抽取所有免费卡池"})
    decision = flow.propose_local(observer.observe(screen))
    assert flow.target_key == "batch_entry"
    equipment = BatchUI()
    equipment.category = 1
    current = BatchGachaObserver(equipment).observe(equipment.screenshot())
    assert current.element("batch_entry").bounds == FREE_BUTTON
    assert current.element("batch_entry").attributes["category"] == "equipment"
    with pytest.raises(WorkflowViolation, match="semantic evidence changed"):
        flow.validate_candidate(current, decision)


def test_loaded_step_up_needs_two_empty_footer_frames_before_switching_categories():
    screen, spans = empty_step_up_frame()
    observer = BatchGachaObserver(RecordedText(spans))
    flow = BatchFreeDrawWorkflow(observer, {"抽取所有免费卡池"})
    first = observer.observe(screen)
    assert first.element("batch_category").attributes["entry"] == "absent"
    assert flow.propose_local(first).move.action == "wait"
    second = observer.observe(Screenshot.from_png(screen.png))
    assert flow.propose_local(second).move.action == "tap"
    assert flow.target_key == "batch_other_tab"
    assert second.element("batch_other_tab").attributes["category"] == "equipment"


def test_empty_footer_on_an_unrecognized_banner_does_not_clear_the_category():
    screen, spans = empty_step_up_frame()
    # Preserve the common shell including tabs, the page title and the record button.
    shell = [span for span in spans if span.bounds.bottom <= 300 or span.bounds.top >= 2798]
    observer = BatchGachaObserver(RecordedText(shell))
    flow = BatchFreeDrawWorkflow(observer, {"抽取所有免费卡池"})
    for _ in range(2):
        observation = observer.observe(Screenshot.from_png(screen.png))
        assert all(e.attributes.get("entry") != "absent" for e in observation.elements)
        assert flow.propose_local(observation).move.action in {"wait", "stop"}
        assert not flow.cleared


@pytest.mark.parametrize("fault", [
    "only_paid", "free_text_on_paid_button", "duplicate_free", "covered_free",
    "paid_text_in_free_button", "modal_over_page", "missing_category_header",
])
def test_unsafe_step_up_evidence_rejects_a_planned_tap_and_new_input(fault):
    screen, spans = step_up_frame()
    text = RecordedText(spans)
    observer = BatchGachaObserver(text)
    flow = BatchFreeDrawWorkflow(observer, {"抽取所有免费卡池"})
    decision = flow.propose_local(observer.observe(screen))
    assert decision.move.action == "tap" and flow.target_key == "batch_entry"
    free = next(span for span in spans if span.text == "所有免费抽抽乐")
    paid = next(span for span in spans if span.text == "付费" and span.bounds.iou(PAID_BUTTON))
    if fault == "only_paid":
        spans.remove(free)
    elif fault == "free_text_on_paid_button":
        spans.remove(free)
        spans.append(free.model_copy(update={"bounds": paid.bounds}))
    elif fault == "duplicate_free":
        spans.append(free)
    elif fault == "covered_free":
        image = screen.image()
        image.paste((20, 20, 20), (220, 2798, 613, 2929))
        screen = Screenshot.from_png(_png(image))
    elif fault == "paid_text_in_free_button":
        spans.append(paid.model_copy(update={"bounds": free.bounds, "score": .3}))
    elif fault == "modal_over_page":
        spans.append(TextSpan(text="确认抽抽乐", score=.99,
                              bounds=Box(left=810, top=1310, right=1045, bottom=1349)))
    elif fault == "missing_category_header":
        spans.remove(next(span for span in spans if span.text == "服装抽抽乐"))

    observation = observer.observe(Screenshot.from_png(screen.png))
    assert not {"batch_entry", "batch_confirm"} & {e.key for e in observation.elements}
    assert all(e.attributes.get("entry") != "absent" for e in observation.elements)
    with pytest.raises(WorkflowViolation):
        flow.validate_candidate(observation, decision)
    fresh_flow = BatchFreeDrawWorkflow(observer, {"抽取所有免费卡池"})
    assert fresh_flow.propose_local(observation).move.action in {"wait", "stop"}
