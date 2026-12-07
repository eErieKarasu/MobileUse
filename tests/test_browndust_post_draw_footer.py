"""Verify the return from a receipted costume draw on the Y700 STEP UP layout."""
import pytest

from perception.screenshot import Screenshot
from perception.text import TextSpan
from perception.types import Box
from test_browndust_batch_gacha import BatchUI, run
from test_browndust_step_up_entry import _png, empty_step_up_frame, step_up_frame


def returned_costume_frame(fault=None):
    screen, spans = (step_up_frame() if fault in {"still_free", "unreadable_free"} else empty_step_up_frame())
    image = screen.image()
    # The failed run's OCR combined the paid label and price and read a title accent.
    spans = [span for span in spans if not (span.bounds.top >= 2508 and span.bounds.bottom < 2580)]
    spans = [span.model_copy(update={"text": "STEPÚP"}) if span.text == "STEPUP" else span for span in spans]
    spans.append(TextSpan(text="付费2,000", score=.99, bounds=Box(left=849, top=2517, right=1096, bottom=2567)))

    if fault == "no_paid_banner_text":
        spans = [span for span in spans if span.text != "STEPÚP" and not 2400 <= span.bounds.top <= 2580]
    elif fault == "unloaded":
        image.paste((20, 20, 20), (0, 300, 1904, 2798))
        spans = [span for span in spans if span.bounds.bottom <= 300 or span.bounds.top >= 2798]
    elif fault == "unreadable_free":
        spans = [span for span in spans if span.text != "所有免费抽抽乐"]
    elif fault == "dialog":
        spans.append(TextSpan(text="确认抽抽乐", score=.99, bounds=Box(left=810, top=1310, right=1045, bottom=1349)))
    elif fault == "dimmed":
        image = image.point(lambda value: value // 3)
    elif fault == "wrong_header":
        spans = [span.model_copy(update={"text": "装备抽抽乐"}) if span.text == "服装抽抽乐" else span for span in spans]
    return _png(image), spans


class AfterResultUI(BatchUI):
    def __init__(self, fault=None):
        super().__init__((5, 1))
        self.returned_png, self.returned_spans = returned_costume_frame(fault)

    def tap(self, x, y):
        super().tap(x, y)
        if self.inputs[-1] == ("commit", 0):
            self.phase = "result"

    def screenshot(self):
        if self.phase == "category" and self.category == 0 and not self.remaining[0]:
            frame = Screenshot.from_png(self.returned_png)
            self.text[frame.fingerprint] = self.returned_spans
            return frame
        return super().screenshot()


@pytest.mark.parametrize("banner", [None, "no_paid_banner_text"], ids=["unstable-paid-ocr", "missing-paid-ocr"])
def test_receipted_costume_draw_switches_to_equipment_when_free_footer_disappears(tmp_path, monkeypatch, banner):
    ui = AfterResultUI(banner)
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    assert ui.inputs == [("open", 0), ("commit", 0), ("return", 0), ("switch", 1),
                         ("open", 1), ("commit", 1), ("return", 1)]
    for category, count in (("costume", 5), ("equipment", 1)):
        submission = result["workflow"]["submissions"][category]
        assert submission["count"] == count and submission["receipt"]


@pytest.mark.parametrize("fault", ["still_free", "unreadable_free", "dialog", "dimmed", "wrong_header", "unloaded"])
def test_receipt_alone_cannot_clear_a_category_or_repeat_the_draw(tmp_path, monkeypatch, fault):
    ui = AfterResultUI(fault)
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "stopped", result
    assert ui.inputs == [("open", 0), ("commit", 0), ("return", 0)]
    assert result["workflow"]["submissions"]["costume"]["receipt"]
    assert not result["workflow"]["cleared_categories"]
