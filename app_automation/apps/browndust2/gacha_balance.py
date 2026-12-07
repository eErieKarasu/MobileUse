"""Read the paid-diamond HUD, or the three balances required by historical receipts."""
from __future__ import annotations

import re
import time

from .gacha_perception import _brightness, _inside
from perception.observation import Evidence, FrameInfo, ObservationError, VisualElement
from perception.text import normalized_text
from perception.types import Box


_LABELS = {
    "paid": ((1140, 195, 1270, 285), {"付费", "付費"}),
    "free": ((1360, 195, 1510, 285), {"免费", "免費"}),
}
_VALUES = {
    "paid": (1257, 205, 1325, 285),
    "free": (1498, 195, 1690, 285),
    "tickets": (1740, 195, 1885, 285),
}
_PAID_CROP = Box(left=1090, top=205, right=1320, bottom=280)
_TICKET_ICON = Box(left=1695, top=220, right=1748, bottom=265)
_NUMBER = re.compile(r"(?:0|[1-9][0-9]{0,8}|[1-9][0-9]{0,2}(?:,[0-9]{3}){1,2})")
_DOTTED_GROUP = re.compile(r"[1-9][0-9]{0,2}(?:\.[0-9]{3}){1,2}")
_VALUE_CROPS = {
    "paid": (_PAID_CROP, Box(left=1257, top=205, right=1325, bottom=280)),
    "free": (Box(left=1360, top=195, right=1690, bottom=285),
             Box(left=1490, top=210, right=1690, bottom=275)),
    "tickets": (Box(left=1695, top=195, right=1885, bottom=285),
                Box(left=1740, top=205, right=1885, bottom=280)),
}
# The STEP UP page shows just the paid-diamond chip at the right edge.
_PAID_LAYOUTS = (
    (_LABELS["paid"][0], _VALUES["paid"], _VALUE_CROPS["paid"]),
    ((1682, 195, 1812, 285), (1799, 205, 1867, 285),
     (Box(left=1632, top=205, right=1862, bottom=280),
      Box(left=1799, top=205, right=1867, bottom=280))),
)


def _intersects(span, region):
    left, top, right, bottom = region
    box = span.bounds
    return box.left < right and box.right > left and box.top < bottom and box.bottom > top


def _numeric_spans(spans, region):
    # Label boxes occasionally overlap a value ROI by a pixel. Their semantic
    # label is checked separately; any other overlapping text is a conflict.
    labels = set().union(*(values for _, values in _LABELS.values()))
    left, top, right, bottom = region
    return [span for span in spans if left <= span.bounds.center[0] < right
            and top <= span.bounds.center[1] < bottom
            and normalized_text(span.text) not in labels]


def balance_element(image, spans, frame: FrameInfo, producer: str) -> VisualElement | None:
    """Return a frame-bound complete HUD fact, or None for any ambiguity.

    Full/cropped OCR spans must already map to the original screenshot pixels.
    Even low-confidence conflicting text prevents a balance from being used.
    """
    return _hud_element(image, spans, frame, producer, _LABELS, _VALUES)


def _hud_element(image, spans, frame, producer, label_regions, value_regions):
    if (frame.width, frame.height) != (1904, 3040) or image.size != (1904, 3040):
        return None
    gray = image.convert("L")
    anchors = []
    for key, (region, words) in label_regions.items():
        labels = [span for span in spans if _inside(span, region)
                  and normalized_text(span.text) in words]
        minimum_brightness = 150 if key == "paid" else 170  # paid text is gold
        if (len(labels) != 1 or labels[0].score < .8
                or _brightness(gray, labels[0]) < minimum_brightness):
            return None
        anchors.extend(labels)
    values = {}
    for key, region in value_regions.items():
        candidates = _numeric_spans(spans, region)
        if len(candidates) != 1:
            return None
        span, = candidates
        text = normalized_text(span.text)
        if (not _inside(span, region) or span.score < .9 or not _NUMBER.fullmatch(text)
                or _brightness(gray, span) < 170):
            return None
        values[key] = str(int(text.replace(",", "")))
        anchors.append(span)
    evidence = [Evidence(source="ocr", producer=producer, frame_fingerprint=frame.fingerprint,
                         region=span.bounds, score=span.score, detail=span.text) for span in anchors]
    if "tickets" not in values:
        label, amount = anchors
        bounds = Box(left=label.bounds.left, top=min(label.bounds.top, amount.bounds.top),
                     right=amount.bounds.right, bottom=max(label.bounds.bottom, amount.bounds.bottom))
        return VisualElement(id="batch_balance", key="batch_balance", role="text", name="付费钻石余额",
                             bounds=bounds, occluded=False, attributes=values, evidence=evidence)
    patch = image.convert("RGB").crop((_TICKET_ICON.left, _TICKET_ICON.top,
                                       _TICKET_ICON.right, _TICKET_ICON.bottom))
    pixels = patch.load()
    red = sum(r >= 90 and r >= g * 1.55 and r >= b * 1.55
              for y in range(patch.height) for x in range(patch.width)
              for r, g, b in (pixels[x, y],))
    if red / (patch.width * patch.height) < .12:
        return None
    evidence.append(Evidence(source="image", producer=producer, frame_fingerprint=frame.fingerprint,
                             region=_TICKET_ICON, detail="抽卡券余额左侧的红色券图标"))
    return VisualElement(id="batch_balance", key="batch_balance", role="text", name="抽卡资源余额",
                         bounds=Box(left=1090, top=195, right=1885, bottom=285),
                         occluded=False, attributes=values, evidence=evidence)


def observe_balance(screen, spans, backend, timeout: float) -> VisualElement | None:
    """Read missing paid zero and verify only a bounded punctuation ambiguity.

    The full frame OCR misses the narrow paid zero on recorded Y700 screens.
    A dotted grouping is not an amount: an independent same-frame crop must
    explicitly read the integer with exactly the same digit sequence. Existing
    numeric disagreements and uncertain/conflicting OCR are never overwritten.
    """
    return _observe_hud(screen, spans, backend, timeout, _LABELS, _VALUES, _VALUE_CROPS)


def observe_paid_balance(screen, spans, backend, timeout: float) -> VisualElement | None:
    """Read one labelled paid balance in either recorded Y700 HUD layout."""
    if (screen.width, screen.height) != (1904, 3040):
        return None
    words = _LABELS["paid"][1]
    matches = [layout for layout in _PAID_LAYOUTS for span in spans
               if _inside(span, layout[0]) and normalized_text(span.text) in words]
    if len(matches) != 1:
        return None
    label, value, crops = matches[0]
    if any(_inside(span, label) and normalized_text(span.text) in _LABELS["free"][1] for span in spans):
        return None
    return _observe_hud(screen, spans, backend, timeout,
                        {"paid": (label, words)}, {"paid": value}, {"paid": crops})


def _observe_hud(screen, spans, backend, timeout, label_regions, value_regions, value_crops):
    started = time.monotonic()
    remaining = lambda: max(0, timeout - (time.monotonic() - started))
    producer = backend.fingerprint
    combined = list(spans)
    refinements = []
    crop_reader = getattr(backend, "recognize_region", None)
    paid_region = value_regions["paid"]
    if not _numeric_spans(spans, paid_region) and callable(crop_reader) and remaining() > 0:
        try:
            result = crop_reader(screen, value_crops["paid"][0], remaining())
            result.validate_for(screen)
            if remaining() <= 0:
                return None
        except ObservationError:
            return None
        combined.extend(span for span in result.spans if _intersects(span, paid_region)
                        and normalized_text(span.text) not in _LABELS["paid"][1])
        producer += ":paid-crop"
    image, frame = screen.image(), FrameInfo.from_screen(screen)
    gray = image.convert("L")
    for key, region in value_regions.items():
        candidates = _numeric_spans(combined, region)
        if len(candidates) != 1:
            continue  # The ordinary complete-HUD validator rejects ambiguity.
        original, = candidates
        label = normalized_text(original.text)
        if not _DOTTED_GROUP.fullmatch(label):
            continue  # Well-formed integers or other text are never replaced.
        if (original.score < .9 or not _inside(original, region)
                or _brightness(gray, original) < 170 or not callable(crop_reader)):
            return None
        digits = label.replace(".", "")
        verified = None
        evidence = [Evidence(source="ocr", producer=backend.fingerprint,
            frame_fingerprint=frame.fingerprint, region=original.bounds, score=original.score,
            detail="原始全图金额分隔符待核验：" + original.text)]
        for bounds in value_crops[key]:
            if remaining() <= 0:
                return None
            try:
                result = crop_reader(screen, bounds, remaining())
                result.validate_for(screen)
                if remaining() <= 0:
                    return None
            except ObservationError:
                return None
            local = _numeric_spans(result.spans, region)
            if len(local) != 1:
                return None
            span, = local
            text = normalized_text(span.text)
            if (span.score < .9 or not _inside(span, region) or _brightness(gray, span) < 170
                    or text.replace(",", "").replace(".", "") != digits):
                return None
            evidence.append(Evidence(source="ocr", producer=result.producer,
                frame_fingerprint=frame.fingerprint, region=span.bounds, score=span.score,
                detail="同帧局部金额复核：" + span.text))
            if _NUMBER.fullmatch(text):
                verified = span
                break
            if not _DOTTED_GROUP.fullmatch(text):
                return None
        if verified is None:
            return None
        combined = [verified if span is original else span for span in combined]
        refinements.extend(evidence)
        producer += ":" + key + "-punctuation-verified"
    balance = _hud_element(image, combined, frame, producer, label_regions, value_regions)
    if balance is not None and refinements:
        balance = balance.model_copy(update={"evidence": [*balance.evidence, *refinements]})
    return balance
