"""Read the paid HUD for daily draws and the complete HUD for historical receipts."""
from io import BytesIO
from pathlib import Path
import json

from PIL import Image, ImageDraw
import pytest

from app_automation.apps.browndust2.gacha_balance import balance_element, observe_balance, observe_paid_balance
from perception.observation import FrameInfo
from perception.screenshot import Screenshot
from perception.text import TextResult, TextSpan
from perception.types import Box


def fixture():
    image = Image.new("RGB", (1904, 3040), (25, 25, 25))
    draw = ImageDraw.Draw(image)
    spans = []
    for text, bounds in (
        ("付费", (1161, 216, 1252, 269)), ("免费", (1400, 216, 1496, 267)),
        ("0", (1274, 222, 1307, 262)), ("61,627", (1507, 214, 1662, 267)),
        ("186", (1765, 216, 1854, 269)),
    ):
        left, top, right, bottom = bounds
        draw.rectangle((left, top, right - 1, bottom - 1), fill="white")
        spans.append(TextSpan(text=text, score=.99,
                              bounds=Box(left=left, top=top, right=right, bottom=bottom)))
    draw.rectangle((1695, 220, 1747, 264), fill=(150, 30, 30))
    buffer = BytesIO(); image.save(buffer, format="PNG")
    screen = Screenshot.from_png(buffer.getvalue())
    return image, spans, screen


def read(image, spans, screen):
    return balance_element(image, spans, FrameInfo.from_screen(screen), "synthetic-hud")


def test_all_three_balances_are_frame_bound_and_commas_normalized():
    image, spans, screen = fixture()
    balance = read(image, spans, screen)
    assert balance.attributes == {"paid": "0", "free": "61627", "tickets": "186"}
    assert len(balance.evidence) == 6
    assert all(e.frame_fingerprint == screen.fingerprint for e in balance.evidence)


def test_ticket_icon_ocr_noise_is_outside_the_amount_cell():
    image, spans, screen = fixture()
    # Recorded costume summary: the OCR misreads the red icon as a faint 心.
    spans.append(TextSpan(text="心", score=.08536,
                          bounds=Box(left=1705, top=223, right=1761, bottom=259)))
    assert read(image, spans, screen).attributes["tickets"] == "186"


@pytest.mark.parametrize("index", [0, 1, 2, 3, 4])
def test_missing_value_or_label_does_not_imply_zero(index):
    image, spans, screen = fixture()
    spans.pop(index)
    assert read(image, spans, screen) is None


@pytest.mark.parametrize("fault", ["duplicate", "low_score_conflict", "dim", "outside", "bad_group", "low_score", "ticket_icon"])
def test_conflicting_or_occluded_hud_is_unknown(fault):
    image, spans, screen = fixture()
    if fault == "duplicate":
        spans.append(spans[2])
    elif fault == "low_score_conflict":
        spans.append(spans[2].model_copy(update={"text": "1", "score": .1}))
    elif fault == "dim":
        ImageDraw.Draw(image).rectangle((1274, 222, 1306, 261), fill=(90, 90, 90))
    elif fault == "outside":
        spans[2] = spans[2].model_copy(update={"bounds": Box(left=1274, top=222, right=1340, bottom=262)})
    elif fault == "bad_group":
        spans[3] = spans[3].model_copy(update={"text": "6,16,27"})
    elif fault == "low_score":
        spans[4] = spans[4].model_copy(update={"score": .89})
    elif fault == "ticket_icon":
        ImageDraw.Draw(image).rectangle((1695, 220, 1747, 264), fill=(25, 25, 25))
    assert read(image, spans, screen) is None


def test_crop_recovers_missing_paid_zero_but_never_replaces_conflicting_full_ocr():
    image, spans, screen = fixture()
    paid = spans.pop(2)
    class Backend:
        fingerprint = "local-crop"
        calls = 0
        def recognize_region(self, current, bounds, timeout):
            self.calls += 1
            assert current is screen and timeout > 0
            return TextResult(frame=FrameInfo.from_screen(current), producer=self.fingerprint,
                              spans=[paid], elapsed_ms=0)
    backend = Backend()
    assert observe_balance(screen, spans, backend, 1).attributes["paid"] == "0"
    assert backend.calls == 1
    spans.append(paid.model_copy(update={"text": "?", "score": .1}))
    assert observe_balance(screen, spans, backend, 1) is None
    assert backend.calls == 1


def test_recorded_result_hud_requires_paid_crop():
    root = Path(__file__).resolve().parents[1]
    directory = root / "logs/y700-acceptance/2026-11-12/151300_local_batch"
    path = directory / "equipment-result-current.ocr.json"
    if not path.is_file():
        pytest.skip("Optional local acceptance evidence is not bundled")
    screen = Screenshot.from_png((directory / "equipment-result-current.png").read_bytes())
    spans = [TextSpan.model_validate(s) for s in json.loads(path.read_text())["text"]]
    assert read(screen.image(), spans, screen) is None
    # This exact crop was verified with local RapidOCR on the recorded PNG;
    # retain the measured geometry rather than treating missing OCR as zero.
    spans.append(TextSpan(text="0", score=.99967,
                          bounds=Box(left=1274, top=222, right=1307, bottom=262)))
    assert read(screen.image(), spans, screen).attributes == {"paid": "0", "free": "61627", "tickets": "186"}


class CropAnswers:
    fingerprint = "punctuation-crop"

    def __init__(self, answers, advance=None):
        self.answers = list(answers)
        self.calls = []
        self.advance = advance

    def recognize_region(self, screen, bounds, timeout):
        self.calls.append((bounds, timeout))
        if self.advance:
            self.advance()
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return TextResult(frame=FrameInfo.from_screen(screen), producer=self.fingerprint,
                          spans=answer, elapsed_ms=0)


def test_paid_balance_ignores_unrelated_unreadable_amounts():
    _, spans, screen = fixture()
    spans[3] = spans[3].model_copy(update={"text": "61.627"})
    spans.pop()  # Missing ticket amount.
    backend = CropAnswers([])
    balance = observe_paid_balance(screen, spans, backend, 1)
    assert balance.attributes == {"paid": "0"}
    assert [item.detail for item in balance.evidence] == ["付费", "0"]
    assert not backend.calls


@pytest.mark.parametrize("variant", ["zero", "nonzero", "crop", "missing_label", "no_amount", "conflict",
                                     "dim", "other_layout", "price", "wrong_label"])
def test_compact_paid_chip_requires_its_label_and_amount(variant):
    image = Image.new("RGB", (1904, 3040), "black")
    label = TextSpan(text="付费", score=.999, bounds=Box(left=1701, top=212, right=1798, bottom=272))
    amount = TextSpan(text="21" if variant == "nonzero" else "0", score=.999,
                      bounds=Box(left=1818, top=222, right=1850, bottom=261))
    for span in (label, amount):
        box = span.bounds
        ImageDraw.Draw(image).rectangle((box.left, box.top, box.right-1, box.bottom-1),
                                        fill="gray" if variant == "dim" else "white")
    stream = BytesIO()
    image.save(stream, format="PNG")
    screen = Screenshot.from_png(stream.getvalue())
    spans = [label, amount]
    backend = CropAnswers([])
    if variant in {"crop", "no_amount"}:
        spans.pop()
        backend = CropAnswers([[amount] if variant == "crop" else []])
    elif variant == "missing_label":
        spans.remove(label)
    elif variant == "conflict":
        spans.append(amount.model_copy(update={"text": "1", "score": .1}))
    elif variant == "other_layout":
        spans.append(label.model_copy(update={"bounds": Box(left=1161, top=216, right=1252, bottom=269)}))
    elif variant == "price":
        spans[1] = amount.model_copy(update={"text": "¥21"})
    elif variant == "wrong_label":
        spans.append(label.model_copy(update={"text": "免费"}))
    balance = observe_paid_balance(screen, spans, backend, 1)
    if variant in {"zero", "nonzero", "crop"}:
        assert balance.attributes == {"paid": amount.text}
        assert all(e.frame_fingerprint == screen.fingerprint for e in balance.evidence)
    else:
        assert balance is None
    if backend.calls:
        assert [box for box, _ in backend.calls] == [Box(left=1632, top=205, right=1862, bottom=280)]


def dotted_fixture(index=3, original="61.627"):
    image, spans, screen = fixture()
    integer = spans[index]
    spans[index] = integer.model_copy(update={"text": original})
    return image, spans, screen, integer


@pytest.mark.parametrize(("index", "original", "integer", "key"), [
    (2, "1.234", "1,234", "paid"),
    (3, "61.627", "61,627", "free"),
    (4, "1.234", "1234", "tickets"),
])
def test_same_frame_crop_verifies_dotted_group_with_exact_digits(index, original, integer, key):
    image, spans, screen, value = dotted_fixture(index, original)
    backend = CropAnswers([[value.model_copy(update={"text": integer})]])
    balance = observe_balance(screen, spans, backend, 1)
    assert balance.attributes[key] == integer.replace(",", "")
    assert len(backend.calls) == 1
    assert any(original in item.detail for item in balance.evidence)
    assert any(integer in item.detail and "复核" in item.detail for item in balance.evidence)
    assert all(item.frame_fingerprint == screen.fingerprint for item in balance.evidence)
    assert read(image, spans, screen) is None  # Dot itself never becomes a value.


def test_two_crop_attempts_share_deadline_and_preserve_dotted_observations(monkeypatch):
    from types import SimpleNamespace
    _, spans, screen, value = dotted_fixture()
    clock = SimpleNamespace(value=0)
    monkeypatch.setattr("app_automation.apps.browndust2.gacha_balance.time", SimpleNamespace(monotonic=lambda: clock.value))
    def advance():
        clock.value += .2
    backend = CropAnswers([[value.model_copy(update={"text": "61.627"})], [value]], advance)
    balance = observe_balance(screen, spans, backend, 1)
    assert balance.attributes["free"] == "61627"
    assert [round(timeout, 2) for _, timeout in backend.calls] == [1, .8]
    assert sum("61.627" in item.detail for item in balance.evidence) == 2


def test_paid_zero_and_punctuation_crops_share_the_same_budget(monkeypatch):
    from types import SimpleNamespace
    _, spans, screen, value = dotted_fixture()
    paid = spans.pop(2)
    clock = SimpleNamespace(value=0)
    monkeypatch.setattr("app_automation.apps.browndust2.gacha_balance.time", SimpleNamespace(monotonic=lambda: clock.value))
    def advance():
        clock.value += .2
    backend = CropAnswers([[paid], [value.model_copy(update={"text": "61.627"})], [value]], advance)
    balance = observe_balance(screen, spans, backend, 1)
    assert balance.attributes == {"paid": "0", "free": "61627", "tickets": "186"}
    assert [round(timeout, 2) for _, timeout in backend.calls] == [1, .8, .6]


@pytest.mark.parametrize("fault", ["different_digits", "low_score", "duplicate", "different_punctuation",
                                   "outside", "still_dotted", "crop_conflict", "cropped_decimal"])
def test_ambiguous_or_conflicting_crop_cannot_replace_full_frame_amount(fault):
    _, spans, screen, value = dotted_fixture()
    answer = [value]
    if fault == "different_digits":
        answer = [value.model_copy(update={"text": "61,628"})]
    elif fault == "low_score":
        answer = [value.model_copy(update={"score": .89})]
    elif fault == "duplicate":
        answer = [value, value]
    elif fault == "different_punctuation":
        answer = [value.model_copy(update={"text": "6,16,27"})]
    elif fault == "outside":
        answer = [value.model_copy(update={"bounds": Box(left=1507, top=214, right=1695, bottom=267)})]
    elif fault == "still_dotted":
        answer = [value.model_copy(update={"text": "61.627"})]
    elif fault == "crop_conflict":
        answer = [value, value.model_copy(update={"text": "9", "score": .1})]
    elif fault == "cropped_decimal":
        answer = [value.model_copy(update={"text": "6162.7"})]
    backend = CropAnswers([answer, answer])
    assert observe_balance(screen, spans, backend, 1) is None


@pytest.mark.parametrize("fault", ["low_score", "duplicate", "wellformed", "decimal", "unknown", "dim", "no_backend"])
def test_punctuation_retry_requires_one_strong_grouping_candidate(fault):
    image, spans, screen, value = dotted_fixture()
    if fault == "low_score":
        spans[3] = spans[3].model_copy(update={"score": .89})
    elif fault == "duplicate":
        spans.append(value.model_copy(update={"text": "0", "score": .1}))
    elif fault == "wellformed":
        spans[3] = value.model_copy(update={"text": "61,628"})
    elif fault == "decimal":
        spans[3] = value.model_copy(update={"text": "6162.7"})
    elif fault == "unknown":
        spans[3] = value.model_copy(update={"text": "?"})
    elif fault == "dim":
        ImageDraw.Draw(image).rectangle((1507, 214, 1661, 266), fill=(80, 80, 80))
        output = BytesIO(); image.save(output, format="PNG")
        screen = Screenshot.from_png(output.getvalue())
    backend = CropAnswers([[value]])
    if fault == "no_backend":
        backend.recognize_region = None
    balance = observe_balance(screen, spans, backend, 1)
    if fault == "wellformed":
        assert balance.attributes["free"] == "61628"  # Never rewrite an explicit valid amount.
    else:
        assert balance is None
    assert not backend.calls


def test_punctuation_retry_does_not_cross_deadline(monkeypatch):
    from types import SimpleNamespace
    _, spans, screen, value = dotted_fixture()
    clock = SimpleNamespace(value=0)
    monkeypatch.setattr("app_automation.apps.browndust2.gacha_balance.time", SimpleNamespace(monotonic=lambda: clock.value))
    def advance():
        clock.value += .2
    backend = CropAnswers([[value.model_copy(update={"text": "61.627"})], [value]], advance)
    assert observe_balance(screen, spans, backend, .1) is None
    assert len(backend.calls) == 1


def test_late_integer_crop_is_not_accepted_after_shared_deadline(monkeypatch):
    from types import SimpleNamespace
    _, spans, screen, value = dotted_fixture()
    clock = SimpleNamespace(value=0)
    monkeypatch.setattr("app_automation.apps.browndust2.gacha_balance.time", SimpleNamespace(monotonic=lambda: clock.value))
    def advance():
        clock.value += .2
    backend = CropAnswers([[value]], advance)
    assert observe_balance(screen, spans, backend, .1) is None


def test_punctuation_crop_must_belong_to_the_current_frame():
    _, spans, screen, value = dotted_fixture()
    other = BytesIO(); Image.new("RGB", (1904, 3040), "white").save(other, format="PNG")
    stale = Screenshot.from_png(other.getvalue())
    class WrongFrame:
        fingerprint = "wrong-frame"
        def recognize_region(self, current, bounds, timeout):
            return TextResult(frame=FrameInfo.from_screen(stale), producer=self.fingerprint,
                              spans=[value], elapsed_ms=0)
    assert observe_balance(screen, spans, WrongFrame(), 1) is None


def test_free_fallback_reads_the_complete_amount_with_bounded_tighter_crop():
    _, spans, screen, value = dotted_fixture()
    class TightAmountCrop:
        fingerprint = "tighter-complete-amount"
        calls = []
        def recognize_region(self, current, bounds, timeout):
            self.calls.append(bounds)
            assert bounds.left <= value.bounds.left and bounds.top <= value.bounds.top
            assert bounds.right >= value.bounds.right and bounds.bottom >= value.bounds.bottom
            # The label/context crop retains the separator ambiguity; the
            # separately calibrated amount crop must read an explicit integer.
            text = value.text if (bounds.top, bounds.bottom) == (210, 275) else "61.627"
            return TextResult(frame=FrameInfo.from_screen(current), producer=self.fingerprint,
                              spans=[value.model_copy(update={"text": text})], elapsed_ms=0)
    backend = TightAmountCrop()
    assert observe_balance(screen, spans, backend, 1).attributes["free"] == "61627"
    assert len(backend.calls) == 2
