"""Local UI evidence for the recorded portrait BrownDust2 layout."""
from __future__ import annotations

import re
import time

from perception.observation import Evidence, FrameInfo, ObservationError, ScreenObservation, VisualElement
from perception.screenshot import Screenshot
from perception.text import TextBackend, TextSpan, normalized_text
from perception.types import Box


HOME = "gacha_home"
HOME_PROMO = "gacha_home_promo"
POOL = "gacha_pool"
CONFIRM_FREE = "gacha_confirm_free_single"
RESULT = "gacha_single_result"
UNVERIFIED_CONFIRMATION = "gacha_confirmation_unverified"

_COST_WARNING = re.compile(r"钻石|鑽石|券|充值|付费|付費|消耗|支付|[¥￥$€]|\d+\s*[连連]")
_POOL_TITLE = re.compile(r"[\u3400-\u9fff·]{1,24}(?P<kind>服装|服裝|装备|裝備)pickup")
_CARD_LABEL = re.compile(r"d-\d{1,3}|\+?\d{1,2}(?:拥有|擁有)|(?:已拥有|已擁有)|\d{1,2}pick")
_SLOT_ORIGINS = (78, 481, 884, 1287)
_TABS = {
    "costume": ((1500, 2860, 1690, 2960), "服装"),
    "equipment": ((1695, 2860, 1880, 2960), "装备"),
}
_PAID_SINGLE = re.compile(r"(?:抽卡券|抽券|券|钻石|鑽石)[×x:]?[1-9]\d*|(?:付费|付費)[×x:]?[1-9]\d*")
_HOME_ANCHORS = (
    ((95, 2320, 260, 2410), "抽抽乐"),
    ((1200, 2315, 1360, 2410), "任务"),
    ((1630, 2315, 1810, 2410), "活动"),
    ((1210, 2820, 1480, 2950), "返回战场"),
)
_RECORD = (1530, 100, 1880, 194)
_POOL_HEADER = (120, 170, 500, 295)
_POOL_PAGE_HEADERS = {"costume": {"服装抽抽乐", "服裝抽抽樂"}, "equipment": {"装备抽抽乐", "裝備抽抽樂"}}
_POOL_HEADER_LABELS = _POOL_PAGE_HEADERS["costume"] | _POOL_PAGE_HEADERS["equipment"]
_MODAL = (370, 1280, 1510, 1780)
_SINGLE_COST = (830, 2516, 1120, 2590)
_SINGLE_COST_CROP = Box(left=865, top=2518, right=1100, bottom=2573)
_SINGLE_BUTTON = Box(left=763, top=2448, right=1182, bottom=2584)
_FREE_PRICE = "免费1次"
_RESULT_SINGLE_COST = (850, 2630, 1135, 2705)
_RESULT_TICKET = (881, 2646, 954, 2677)
_RESULT_POINTS_VALUE = re.compile(r"[0-9]{1,5}")


def _inside(span: TextSpan, region: tuple[int, int, int, int]) -> bool:
    left, top, right, bottom = region
    box = span.bounds
    return left <= box.left < box.right <= right and top <= box.top < box.bottom <= bottom


def _unique(spans: list[TextSpan], region: tuple[int, int, int, int], label, minimum: float = .5):
    predicate = (lambda text: text == label) if isinstance(label, str) else label
    found = [span for span in spans if span.score >= minimum and _inside(span, region)
             and predicate(normalized_text(span.text))]
    return found[0] if len(found) == 1 else None


def _brightness(gray, span: TextSpan) -> int:
    box = span.bounds
    histogram = gray.crop((box.left, box.top, box.right, box.bottom)).histogram()
    brightest_tenth = sum(histogram) * .1
    count = 0
    for value in range(255, -1, -1):
        count += histogram[value]
        if count >= brightest_tenth:
            return value
    return 0


def _single_price(spans, gray):
    left, top, right, bottom = _SINGLE_COST
    price = [span for span in spans
             if left <= span.bounds.center[0] < right and top <= span.bounds.center[1] < bottom]
    labels = [normalized_text(span.text) for span in price]
    if len(price) == 1:
        if (labels[0] == _FREE_PRICE and _inside(price[0], _SINGLE_COST) and
                price[0].score >= .5 and _brightness(gray, price[0]) >= 150):
            return "free", price
        if _PAID_SINGLE.fullmatch(labels[0]):
            return "paid", price
    if any(label.rstrip("・:") != _FREE_PRICE and (_COST_WARNING.search(label) or any(c.isdigit() for c in label))
           for label in labels):
        return "conflict", price
    return "unknown", price


def _centered_control(span: TextSpan, width: int, height: int, vertical_offset: int = 0) -> Box:
    x, y = span.bounds.center
    y += vertical_offset
    return Box(left=x-width//2, top=y-height//2, right=x+width//2, bottom=y+height//2)


def _blue_fill(image) -> bool:
    # Both sides of the labeled button must be lit cyan in the current frame.
    for x in (800, 1139):
        patch = image.crop((x - 5, 2492, x + 5, 2502)).convert("RGB")
        pixels = patch.load()
        colors = (pixels[column, row] for row in range(patch.height) for column in range(patch.width))
        cyan = sum(blue >= 185 and green >= 145 and green - red >= 50 for red, green, blue in colors)
        if cyan < 70:
            return False
    return True


def _white_arrow(gray) -> bool:
    # The recorded left-chevron stays in the same button region on the result
    # view even as the banner and scenery change. Check its local stroke shape.
    def lit(x, y):
        return gray.getpixel((x, y)) >= 205

    rows = ((2845, 105, 118), (2853, 97, 113), (2863, 87, 104),
            (2873, 95, 111), (2883, 103, 118))
    return (all(any(lit(x, y) for x in range(left, right)) for y, left, right in rows)
            and not any(lit(123, y) for y, _, _ in rows))


def _result_ticket_visible(image) -> bool:
    # The red ticket stays visible on the single-draw price strip during animation.
    patch = image.crop(_RESULT_TICKET)
    pixels = patch.load()
    colors = (pixels[x, y] for y in range(patch.height) for x in range(patch.width))
    return sum(red >= 100 and red >= green * 1.7 and red >= blue * 1.7 for red, green, blue in colors) >= 450


def _card_controls(image, spans, frame_fingerprint, producer):
    """Expose the observed viewport row, with selection and marker as facts."""
    rgb = image.convert("RGB")
    pixels = rgb.load()

    def gold_line(left, top):
        return any(sum(red >= 155 and 4 <= red - green <= 95 and green >= 105 and green - blue >= 35
                       for red, green, blue in (pixels[x, y] for x in range(left + 22, left + 122))) >= 75
                   for y in top)

    def marked(right):
        def count_red(y):
            return sum(red >= 125 and red >= green * 1.65 and red >= blue * 1.55 and green <= 130
                       for red, green, blue in (pixels[x, y] for x in range(right - 28, right + 4)))
        return (all(count_red(y) >= 15 for y in (2140, 2150, 2160)) and
                any(min(pixels[x, y]) >= 185 for x in range(right - 15, right - 5)
                    for y in range(2143, 2156)))

    selected = [index for index, left in enumerate(_SLOT_ORIGINS, 1)
                if gold_line(left, range(2138, 2146)) and gold_line(left, range(2309, 2315))]
    if len(selected) != 1:
        return [], None

    cards = []
    for index, left in enumerate(_SLOT_ORIGINS, 1):
        right = left + 387
        labels = [span for span in spans if span.score >= .3 and _inside(span, (left, 2138, right, 2317))
                  and _CARD_LABEL.fullmatch(normalized_text(span.text))]
        if not labels:
            continue
        bounds = Box(left=left, top=2142, right=right, bottom=2313)
        key = f"pool_card_{index}"
        attrs = {"slot": str(index), "selected": str(index == selected[0]), "marked": str(marked(right))}
        cards.append(VisualElement(id=key, key=key, name=f"卡池卡片 {index}", role="button",
            bounds=bounds, enabled=True, occluded=False, attributes=attrs,
            evidence=[Evidence(source="ocr", producer=producer, frame_fingerprint=frame_fingerprint,
                               region=span.bounds, score=span.score, detail=span.text) for span in labels]))
    clipped_label = _unique(spans, (1693, 2138, 1832, 2317), _CARD_LABEL.fullmatch, .3)
    if clipped_label and len(cards) >= 3:
        bounds = Box(left=78, top=2142, right=1832, bottom=2313)
        cards.append(VisualElement(id="pool_strip", key="pool_strip", name="带截断卡片的卡池栏", role="container",
            bounds=bounds, enabled=True, occluded=False, attributes={"selected_slot": str(selected[0])},
            evidence=[Evidence(source="ocr", producer=producer, frame_fingerprint=frame_fingerprint,
                               region=clipped_label.bounds, score=clipped_label.score, detail=clipped_label.text)]))
    return cards, str(selected[0])


class GachaObserver:
    """Require spatially separate UI anchors, with no comparison of background pixels."""

    id = "browndust2-gacha-ocr-v1"

    def __init__(self, text: TextBackend):
        self.text_backend = text
        self.fingerprint = f"{self.id}:{text.fingerprint}"

    def observe(self, screen: Screenshot) -> ScreenObservation:
        return self.observe_with_timeout(screen, 3)

    def observe_with_timeout(self, screen: Screenshot, timeout: float) -> ScreenObservation:
        frame = FrameInfo.from_screen(screen)
        if (frame.width, frame.height) != (1904, 3040):
            return ScreenObservation(frame=frame, observer_id=self.id,
                                     diagnostics=["Free draw has no calibration for this viewport"])
        deadline = time.monotonic() + min(3, timeout)
        text = self.text_backend.recognize(screen, min(3, timeout))
        text.validate_for(screen)
        return self._classify(screen, text.spans, deadline)

    def _promo_background(self, spans, gray, home):
        visible = (home[0], home[2], home[3])
        return visible if all(visible) and max(_brightness(gray, span) for span in visible) < 100 else ()

    def _classify(self, screen: Screenshot, spans: list[TextSpan], deadline: float) -> ScreenObservation:
        frame = FrameInfo.from_screen(screen)
        image = screen.image()
        gray = image.convert("L")

        def read(region, label, minimum=.5):
            return _unique(spans, region, label, minimum)

        def evidence(span, producer=self.fingerprint):
            return Evidence(source="ocr", producer=producer, frame_fingerprint=frame.fingerprint,
                            region=span.bounds, score=span.score, detail=span.text)

        def scene(name, anchors, *, modal=False, target=None, elements=(), visual_evidence=()):
            return ScreenObservation(frame=frame, observer_id=self.id, scene_id=name, scene_status="known",
                overlay_state="present" if modal else "not_observed", description=name,
                evidence=[*(evidence(span) for span in anchors), *visual_evidence],
                elements=[*elements, *([target] if target else [])])

        def button(key, span, bounds, name, *, attrs=None):
            return VisualElement(id=key, key=key, name=name, text=normalized_text(span.text), role="button",
                bounds=bounds, enabled=True, occluded=False, attributes=attrs or {}, evidence=[evidence(span)])

        modal_title = read((750, 1290, 1140, 1405), "确认抽抽乐")
        if modal_title:
            question = read((745, 1398, 1160, 1474), "是否抽取抽抽乐?")
            free_message = read((745, 1468, 1160, 1548), "可免费进行1次")
            free_price = read((815, 1540, 1115, 1630), "免费1次")
            cancel = read((665, 1660, 855, 1765), "取消")
            confirm = read((1050, 1660, 1270, 1765), "购买")
            anchors = (modal_title, question, free_message, free_price, cancel, confirm)
            conflict = any(_inside(span, _MODAL) and span not in anchors and
                (span.score >= .5 or _COST_WARNING.search(normalized_text(span.text))) for span in spans)
            if all(anchors) and not conflict and all(_brightness(gray, span) >= 150 for span in anchors):
                return scene(CONFIRM_FREE, anchors, modal=True,
                             target=button("confirm_free", confirm, _centered_control(confirm, 380, 86),
                                           "购买（免费1次确认）"))
            return scene(UNVERIFIED_CONFIRMATION, [modal_title], modal=True)

        home = [read(region, label) for region, label in _HOME_ANCHORS]
        promo = read((315, 520, 1140, 710), "万圣节每日钻石通行证")
        promo_price = read((720, 2190, 1185, 2325), lambda text: re.fullmatch(r"购买jp¥[\d,]+", text))
        if promo and promo_price and min(_brightness(gray, span) for span in (promo, promo_price)) >= 170:
            visible_behind_promo = self._promo_background(spans, gray, home)
            if visible_behind_promo:
                return scene(HOME_PROMO, [promo, promo_price, *visible_behind_promo], modal=True)
        if all(home) and min(_brightness(gray, span) for span in home) >= 180:
            return scene(HOME, home, target=button("open_gacha", home[0],
                         _centered_control(home[0], 122, 146, -56), "抽抽乐"))

        record = read(_RECORD, lambda text: text in {"抽抽乐记录", "+抽抽乐记录"}, .3)
        points = read((385, 1915, 685, 2040), "抽抽乐点数")
        pool = read((360, 1260, 1000, 1390), _POOL_TITLE.fullmatch, .8)
        single = read((850, 2420, 1115, 2525), "抽1次", .3)
        if all((record, points, pool, single)) and _blue_fill(image) and all(
                _brightness(gray, span) >= 150 for span in (record, points)):
            category = "costume" if _POOL_TITLE.fullmatch(normalized_text(pool.text))["kind"] in {"服装", "服裝"} else "equipment"
            header = read(_POOL_HEADER, _POOL_HEADER_LABELS.__contains__, .8)
            if header and _brightness(gray, header) >= 180:
                if normalized_text(header.text) not in _POOL_PAGE_HEADERS[category]:
                    return ScreenObservation(frame=frame, observer_id=self.id,
                                             diagnostics=["Draw page header and pool category disagree"])
            elif _brightness(gray, pool) < 150:
                return ScreenObservation(frame=frame, observer_id=self.id,
                                         diagnostics=["Draw page and pool title lack visible anchors"])
            else:
                header = None
            scope = normalized_text(pool.text).removesuffix("pickup") + "Pickup池"
            status, price = _single_price(spans, gray)
            price_evidence = [evidence(span) for span in price]
            crop_reader = getattr(self.text_backend, "recognize_region", None)
            remaining = deadline - time.monotonic()
            if status == "unknown" and callable(crop_reader) and remaining > 0:
                try:
                    cropped = crop_reader(screen, _SINGLE_COST_CROP, remaining)
                    cropped.validate_for(screen)
                except ObservationError:
                    pass  # A failed crop leaves the current price unconfirmed.
                else:
                    status, cropped_price = _single_price(cropped.spans, gray)
                    price_evidence.extend(evidence(span, cropped.producer) for span in cropped_price)
            cards, selected = _card_controls(image, spans, frame.fingerprint, self.fingerprint)
            tabs = {kind: read(region, label, .3) for kind, (region, label) in _TABS.items()}
            if all(tabs.values()) and all(_brightness(gray, span) >= 130 for span in tabs.values()):
                for kind, tab in tabs.items():
                    cards.append(button(f"tab_{kind}", tab, _centered_control(tab, 146, 124, -45),
                                        _TABS[kind][1], attrs={"category": kind}))
            pool_key = {"scope_id": scope, "category": category, "slot": selected or ""}
            identity = VisualElement(id="pool_identity", key="pool_identity", role="text",
                name="当前卡池", text=normalized_text(pool.text), bounds=pool.bounds,
                attributes={**pool_key, "price_status": status}, evidence=[evidence(pool), *price_evidence])
            target = button("single_draw", single, _SINGLE_BUTTON, "抽1次", attrs=pool_key)
            anchors = [record, points, pool, single]
            if header:
                anchors.append(header)
            return scene(POOL, anchors, target=target, elements=[*cards, identity])

        result_points = read((615, 2320, 905, 2455), "抽抽乐点数")
        result_single = read((865, 2555, 1100, 2640), "抽1次")
        if result_points and result_single and not record:
            previous = read((915, 2355, 1045, 2445), _RESULT_POINTS_VALUE.fullmatch, .8)
            current = read((1135, 2355, 1300, 2445), _RESULT_POINTS_VALUE.fullmatch, .8)
            free = any(_inside(span, _RESULT_SINGLE_COST) and
                       re.search(r"免费|免費", normalized_text(span.text)) for span in spans)
            if (previous and current and int(normalized_text(current.text)) == int(normalized_text(previous.text)) + 1
                    and not free and _result_ticket_visible(image)):
                left, top, right, bottom = _RESULT_TICKET
                ticket = Evidence(source="image", producer=self.fingerprint, frame_fingerprint=frame.fingerprint,
                    region=Box(left=left, top=top, right=right, bottom=bottom),
                    detail="单抽费用栏显示红色抽卡券图标")
                target = None
                if _white_arrow(gray):
                    bounds = Box(left=58, top=2826, right=153, bottom=2899)
                    target = VisualElement(id="result_back", key="result_back", role="button",
                        name="结果页返回箭头", bounds=bounds, enabled=True, occluded=False,
                        evidence=[Evidence(source="image", producer=self.fingerprint, frame_fingerprint=frame.fingerprint,
                                           region=bounds, detail="左下返回箭头局部形状")])
                return scene(RESULT, [result_points, previous, current, result_single], target=target,
                             visual_evidence=[ticket])
        return self._unrecognized_scene(image, spans, frame)

    def _unrecognized_scene(self, image, spans, frame):
        return ScreenObservation(frame=frame, observer_id=self.id,
                                 diagnostics=["No supported free-draw scene and target evidence"])
