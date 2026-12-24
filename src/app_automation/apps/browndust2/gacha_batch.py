"""Local daily batch draw, scoped to the selected BrownDust2 category."""
import re
import time
from . import RESOURCE_DIR

from .autonomy import ActionCost, AutonomousRequest
from .gacha_balance import observe_balance, observe_paid_balance
from .gacha_batch_animation import BATCH_ANIMATION, classify_batch_animation
from .gacha_batch_result import result_cards
from .gacha_batch_state import BatchState
from .gacha_batch_recovery import BatchRecovery
from .gacha_startup import (
    PANEL_DISMISS_TARGETS, STARTUP_ENTRIES, StartupRecognizer, StartupWorkflow, startup_effect, startup_nodes,
)
from .gacha_perception import (
    CONFIRM_FREE, HOME, HOME_PROMO, RESULT, UNVERIFIED_CONFIRMATION, GachaObserver,
    _POOL_HEADER, _POOL_PAGE_HEADERS, _RECORD, _TABS, _brightness, _card_controls, _centered_control,
    _inside, _unique, _white_arrow,
)
from perception.observation import Evidence, FrameInfo, ObservationError, ScreenObservation, VisualElement
from perception.pages import PageRecognizer
from perception.text import normalized_text
from perception.types import Box
from tasks.graph import Node
from tasks.workflow import WorkflowViolation


CATEGORY_PAGE = "gacha_batch_category"
BATCH_CONFIRM = "gacha_batch_confirmation"
BATCH_RESULT = "gacha_batch_result"
_ENTRY_REGION = (220, 2798, 613, 2929)
_ENTRY = Box(left=223, top=2810, right=601, bottom=2925)
_ENTRY_LABELS = {"所有免费抽抽乐", "所有免費抽抽樂"}
_GLOW_REGIONS = {"costume": (1520, 2800, 1678, 2860), "equipment": (1700, 2800, 1858, 2860)}
_COUNT = re.compile(r"(?:可)?免[费費](?:[进進]行|抽取)?([1-9]|10)次")
_BATCH_DESCRIPTION = re.compile(r"目前有([1-9]|10)次免[费費](服[装裝]|[装裝][备備])抽抽[乐樂]可以抽取[。.]?")
_DIALOG_WORDS = {"确认抽抽乐", "確認抽抽樂", "确认", "確認", "取消", "是否全部进行?", "是否全部進行?"}
_BATCH_MODAL = (365, 1220, 1550, 1825)
_RESULT_TITLES = {"抽取结果", "抽取結果", "抽抽乐结果", "抽抽樂結果", "抽取结果总览", "抽取結果總覽"}
_RESULT_PROGRESS = re.compile(r"(?P<current>[0-9]{1,4})/(?P<total>1000|100)(?:[?③3])?")
_STARTUP_NAVIGATION = (*STARTUP_ENTRIES, "close_promo", "return_from_mail", "open_gacha")


def _result_progress(text):
    match = _RESULT_PROGRESS.fullmatch(text)
    return match if match and int(match["current"]) <= int(match["total"]) else None


def _fraction(image, region, predicate):
    patch = image.crop(region)
    pixels = patch.load()
    return sum(predicate(*pixels[x, y]) for y in range(patch.height) for x in range(patch.width)) / (patch.width * patch.height)


def _blue(red, green, blue):
    return blue >= 110 and blue >= red + 45 and blue >= green + 18


def _loaded_pool_layout(spans, gray, category):
    """Recognize ordinary or event controls without reading their prices."""
    single = _unique(spans, (480, 2400, 1160, 2550), "抽1次", .65)
    banner = _unique(spans, (310, 1000, 800, 1180), "stepup", .8)
    step = _unique(spans, (775, 2430, 1120, 2520), {"step1抽抽乐", "step1抽抽樂"}.__contains__, .8)
    if single and not banner and not step and _brightness(gray, single) >= 150:
        return "ordinary", [single]
    if (category == "costume" and not single and banner and step
            and min(_brightness(gray, s) for s in (banner, step)) >= 140):
        return "loaded", [banner, step]
    return None, []


def _carousel_evidence(image, spans, frame, producer):
    # A selected card and a separate card identify a loaded carousel, even
    # while the promotional artwork and price text are animating.
    controls, selected_slot = _card_controls(image, spans, frame.fingerprint, producer)
    cards = [item for item in controls if item.role == "button"]
    selected = next((card for card in cards if card.attributes["slot"] == selected_slot), None)
    if len(cards) < 2 or selected is None:
        return []
    selection = Evidence(source="image", producer=producer, frame_fingerprint=frame.fingerprint,
                         region=selected.bounds, detail="卡池栏显示选中的金框卡片")
    return [selection, *(item for card in cards for item in card.evidence)]


def _element(observation, key):
    return next((item for item in observation.elements if item.key == key), None)


class BatchGachaObserver(GachaObserver):
    startup_recognizer = StartupRecognizer
    detect_batch_animation = True

    def __init__(self, text, *, legacy_balances=False, mail_return=False):
        super().__init__(text)
        self.startup = self.startup_recognizer()
        self.legacy_balances = legacy_balances
        self._read_balance = observe_balance if legacy_balances else observe_paid_balance
        balance_mode = "legacy-three-balances" if legacy_balances else "paid-balance"
        self.fingerprint += f":{self.startup.fingerprint}:batch-entry-v5:{balance_mode}"
        if self.detect_batch_animation and not legacy_balances:
            self.fingerprint += ":animation-skip-v1"
        self.mail_pages = None
        if mail_return:
            self.mail_pages = PageRecognizer(RESOURCE_DIR / "detectors/mail-ui/pages.yaml")
            self.fingerprint += ":mail-return-v1:" + self.mail_pages.fingerprint

    def _unrecognized_scene(self, image, spans, frame):
        if self.detect_batch_animation and not self.legacy_balances:
            animation = classify_batch_animation(image, spans, frame, self.id, self.fingerprint)
            if animation is not None:
                return animation
        return super()._unrecognized_scene(image, spans, frame)

    def _classify(self, screen, spans, deadline):
        image = screen.image()
        gray = image.convert("L")
        frame = FrameInfo.from_screen(screen)
        startup = self.startup.classify(screen, spans, self.id, self.fingerprint)
        if startup is not None:
            return startup
        balance = self._read_balance(screen, spans, self.text_backend, max(.01, deadline - time.monotonic()))

        def ocr(span):
            return Evidence(source="ocr", producer=self.fingerprint, frame_fingerprint=frame.fingerprint,
                            region=span.bounds, score=span.score, detail=span.text)

        def visual(bounds, detail):
            return Evidence(source="image", producer=self.fingerprint, frame_fingerprint=frame.fingerprint,
                            region=bounds, detail=detail)

        def button(key, bounds, facts, evidence):
            return VisualElement(id=key, key=key, role="button", name=key, bounds=bounds, enabled=True,
                                 occluded=False, attributes=facts, evidence=evidence)

        def scene(name, evidence, elements=(), *, modal=False):
            return ScreenObservation(frame=frame, observer_id=self.id, scene_id=name, scene_status="known",
                                     overlay_state="present" if modal else "not_observed", description=name,
                                     evidence=evidence, elements=[*elements, *([balance] if balance else [])])

        header = _unique(spans, _POOL_HEADER, lambda label: any(label in words for words in _POOL_PAGE_HEADERS.values()), .8)
        category = next((key for key, labels in _POOL_PAGE_HEADERS.items()
                         if header and normalized_text(header.text) in labels), None)

        # Modal OCR geometry and wording must match a bounded, explicitly free batch contract.
        title = _unique(spans, (620, 1090, 1290, 1550), {"确认抽抽乐", "確認抽抽樂"}.__contains__, .8)
        if title:
            # Inspect the live dialog panel, excluding the animated background
            # above it and the pool progress counter immediately below it.
            # Every extra span inside the panel stays a conflict at any score.
            fields = [span for span in spans if _inside(span, _BATCH_MODAL)]
            words = [normalized_text(span.text) for span in fields]
            count_spans = [span for span in fields if span.score >= .8 and _COUNT.fullmatch(normalized_text(span.text))]
            counts = {match[1] for word in words if (match := _COUNT.fullmatch(word))}
            description = _unique(spans, (560, 1390, 1350, 1480), _BATCH_DESCRIPTION.fullmatch, .8)
            described = _BATCH_DESCRIPTION.fullmatch(normalized_text(description.text)) if description else None
            described_category = ("costume" if described and described[2].startswith("服") else "equipment")
            question = _unique(spans, (745, 1468, 1160, 1548), {"是否全部进行?", "是否全部進行?"}.__contains__, .8)
            confirm = _unique(spans, (1020, 1580, 1355, 1920), {"确认", "確認"}.__contains__, .8)
            cancel = _unique(spans, (580, 1580, 880, 1920), "取消", .8)
            if (category and described and described_category == category and question and confirm and cancel
                    and count_spans and counts == {described[1]}
                    and all(word in _DIALOG_WORDS or _COUNT.fullmatch(word) or _BATCH_DESCRIPTION.fullmatch(word) for word in words)
                    and all(_brightness(gray, span) >= 150 for span in (title, description, question, confirm, cancel, *count_spans))):
                count, = counts
                bounds = _centered_control(confirm, 150, 70)
                control = button("batch_confirm", bounds, {"category": category, "count": count},
                                 [ocr(span) for span in (title, count_spans[0], confirm, header)])
                return scene(BATCH_CONFIRM, [ocr(span) for span in fields], [control], modal=True)
            return scene(UNVERIFIED_CONFIRMATION, [ocr(title)], modal=True)

        record = _unique(spans, _RECORD, {"+抽抽乐记录", "抽抽乐记录"}.__contains__, .5)
        if category and record and _white_arrow(gray) and _brightness(gray, header) >= 180 and _brightness(gray, record) >= 150:
            glow = {key: _fraction(image, region, _blue) for key, region in _GLOW_REGIONS.items()}
            other = next(key for key in _TABS if key != category)
            if glow[category] >= .22 and glow[other] <= .12:
                dialog = [span for span in spans if _inside(span, _BATCH_MODAL) and
                          re.search(r"确认|確認|确定|確定|取消|是否|购买|購買|支付|消耗|充值", normalized_text(span.text))]
                if dialog:
                    return scene(UNVERIFIED_CONFIRMATION, [ocr(span) for span in dialog], modal=True)
                labels = [span for span in spans if normalized_text(span.text) in _ENTRY_LABELS]
                footer = [span for span in spans if span.bounds.iou(_ENTRY) > 0]
                layout, anchors = _loaded_pool_layout(spans, gray, category)
                layout_evidence = [ocr(span) for span in anchors]
                if not layout:
                    layout_evidence = _carousel_evidence(image, spans, frame, self.fingerprint)
                    if layout_evidence:
                        layout = "loaded"
                dark = _fraction(image, _ENTRY_REGION, lambda r, g, b: max(r, g, b) <= 55)
                status = "unknown"
                controls = []
                entry_evidence = []
                if (len(labels) == 1 and footer == labels and labels[0].score >= .8
                        and _inside(labels[0], (_ENTRY.left, _ENTRY.top, _ENTRY.right, _ENTRY.bottom))
                        and _brightness(gray, labels[0]) >= 150 and _fraction(image, _ENTRY_REGION, _blue) >= .06):
                    status = "available"
                    entry_evidence = [ocr(labels[0]), visual(_ENTRY, "蓝色批量免费按钮")]
                    controls.append(button("batch_entry", _ENTRY, {"category": category}, entry_evidence))
                # A dark footer alone is also possible during loading or on an
                # uncalibrated banner. Require a positively loaded pool layout.
                elif layout and not labels and not footer and dark >= .985 and not any(
                        _inside(span, (465, 2470, 1170, 2620)) and normalized_text(span.text) in {"免费1次", "免費1次"}
                        for span in spans):
                    status = "absent"
                    entry_evidence = [visual(_ENTRY, "页脚入口区域已恢复为空")]
                category_evidence = [ocr(header), ocr(record), *layout_evidence, *entry_evidence]
                facts = {"category": category, "entry": status}
                if layout:
                    facts["layout"] = layout
                # The terminal anchor is the fixed header container. OCR glyph
                # boxes fluctuate inside it; retain those boxes as evidence.
                controls.append(VisualElement(id="batch_category", key="batch_category", role="text",
                    name="服装抽抽乐" if category == "costume" else "装备抽抽乐",
                    bounds=Box(left=_POOL_HEADER[0], top=_POOL_HEADER[1], right=_POOL_HEADER[2], bottom=_POOL_HEADER[3]),
                    attributes=facts, evidence=category_evidence))
                region, label = _TABS[other]
                tab = _unique(spans, region, label, .5)
                if layout and tab and _brightness(gray, tab) >= 130:
                    controls.append(button("batch_other_tab", _centered_control(tab, 146, 124, -45),
                                           {"category": other}, [ocr(tab), ocr(header)]))
                return scene(CATEGORY_PAGE, category_evidence, controls)

        # Some versions return directly to the category. A separate summary
        # must show both its title and the complete result counter.
        # The live portrait summary has no title: use its repeated card frames,
        # resource HUD, progress row, white canvas, and return control together.
        progress = _unique(spans, (780, 2200, 1160, 2360), _result_progress, .8)
        has_draw_control = any(_inside(span, (200, 2350, 1700, 2750)) and
                              re.search(r"抽[0-9]+次|确认|確認|购买|購買", normalized_text(span.text)) for span in spans)
        white = all(_fraction(image, region, lambda r, g, b: min(r, g, b) >= 180) >= .95
                    for region in ((150, 400, 600, 850), (1350, 400, 1750, 850), (350, 2400, 1550, 2750)))
        if balance and progress and not record and not has_draw_control and white and _white_arrow(gray):
            cards = result_cards(image)
            bounds = Box(left=58, top=2826, right=153, bottom=2899)
            counter = _result_progress(normalized_text(progress.text))
            facts = {"count": str(len(cards)), "progress": counter["current"], "progress_total": counter["total"]}
            card_evidence = [visual(box, f"批量结果卡框，相关分数{score:.3f}") for box, score in cards]
            target = button("batch_result_back", bounds, facts,
                            [*card_evidence, ocr(progress), visual(bounds, "结果页左下返回箭头")])
            return scene(BATCH_RESULT, [ocr(progress), *balance.evidence], [target])
        result = _unique(spans, (320, 160, 1580, 720), _RESULT_TITLES.__contains__, .8)
        count = _unique(spans, (100, 2210, 880, 2780), re.compile(r"[1-9][0-9]?/[1-9][0-9]?").fullmatch, .8)
        if result and count and not record and _white_arrow(gray):
            current, total = normalized_text(count.text).split("/")
            if current == total:
                bounds = Box(left=58, top=2826, right=153, bottom=2899)
                target = button("batch_result_back", bounds, {"count": total},
                                [ocr(result), ocr(count), visual(bounds, "结果页左下返回箭头")])
                return scene(BATCH_RESULT, [ocr(result), ocr(count)], [target])
        observation = super()._classify(screen, spans, deadline)
        if self.mail_pages is not None and observation.classified_scene == "unknown" and _white_arrow(gray):
            mailbox = self.mail_pages.observe(screen)
            if mailbox.page == "mail_empty":
                empty = mailbox.target("empty_evidence")
                proof = Evidence(source="template", producer=self.mail_pages.fingerprint,
                    frame_fingerprint=frame.fingerprint, region=empty.bounds, score=empty.match_score,
                    detail="普通邮箱布局与空状态锚点：" + "、".join(mailbox.evidence))
                bounds = Box(left=58, top=2826, right=153, bottom=2899)
                back = button("mail_back", bounds, {}, [visual(bounds, "空邮箱左下角的白色返回箭头")])
                return scene("mail_empty", [proof], [back])
        return observation


class BatchFreeDrawWorkflow(BatchRecovery, BatchState, StartupWorkflow):
    id = "browndust2-free-draw-v1"
    local_verification = True
    preferred_rotation = "portrait"

    def __init__(self, observer, goals):
        self.init_state()
        self.goals = goals
        self.cleared = {}
        self.previous_empty = None
        self.opened = set()
        self.verified_entry_balance = False
        self.category_in_flight = None
        self.submitted_count = None
        self.switching_to = None
        self.unclear_frames = 0
        self.startup_waits = 0
        self.reached_gacha = False
        pages = ("finish", "open_batch", "switch_category", "observe_page")
        home_route = (*_STARTUP_NAVIGATION, *pages)
        confirm_nodes = ("commit_batch", "missing_confirmation_balance", "unverified_confirmation", "orphaned_confirmation")
        nodes = (
            *startup_nodes(home_route),
            Node("close_promo", HOME_PROMO, "back", "关闭已识别的通行证弹窗",
                 overlays=("present",), next=home_route, max_visits=3),
            Node("return_from_mail", "mail_empty", "tap", "从已确认的空邮箱返回大厅",
                 target="mail_back", label="返回", next=("open_gacha",), max_waits=8, max_visits=1),
            Node("open_gacha", HOME, "tap", "打开抽抽乐", target="open_gacha", next=pages, max_waits=8),
            Node("return_single", RESULT, "tap", "从单抽结果页返回抽抽乐", target="result_back", next=pages),
            Node("open_batch", CATEGORY_PAGE, "tap", "打开当前分类的批量免费确认框",
                 target="batch_entry", next=confirm_nodes, max_waits=5,
                 when=lambda flow, obs: flow._can_open(obs)),
            # Old journals may refer to this navigation. No route can select it for dispatch.
            Node("inspect_balance_pool", CATEGORY_PAGE, "tap", "核验旧版切换卡池导航",
                 target="pool_card_2", next=pages, max_waits=5, max_visits=1, when=lambda flow, obs: False),
            Node("commit_batch", BATCH_CONFIRM, "tap", "确认当前分类的批量免费抽取",
                 target="batch_confirm", overlays=("present",), next=("return_batch", *pages), max_waits=45,
                 when=lambda flow, obs: flow._can_commit(obs),
                 expected="本分类显示批量抽取结果，或回到已加载的同分类且批量免费入口消失"),
            Node("unverified_confirmation", UNVERIFIED_CONFIRMATION, "stop", "批量确认框的费用或次数无法核验",
                 overlays=("present",)),
            Node("missing_confirmation_balance", BATCH_CONFIRM, "stop", "已打开免费确认框，提交前未能核验付费钻石余额",
                 overlays=("present",), when=lambda flow, obs: flow._own_confirmation(obs)),
            Node("orphaned_confirmation", BATCH_CONFIRM, "stop", "批量确认框缺少本轮打开记录",
                 overlays=("present",)),
            Node("return_batch", BATCH_RESULT, "tap", "从批量结果返回当前分类",
                 target="batch_result_back", next=pages, max_waits=6),
            Node("switch_category", CATEGORY_PAGE, "tap", "切到尚未检查的另一类抽抽乐",
                 target="batch_other_tab", next=pages, max_waits=6,
                 when=lambda flow, obs: flow._can_switch(obs)),
            Node("observe_page", CATEGORY_PAGE, "stop", "未能确认当前分类的免费入口或可用页签"),
            Node("finish", CATEGORY_PAGE, "finish", "服装和装备两类的批量免费入口均已确认消失",
                 target="batch_category", when=lambda flow, obs: flow._can_finish(obs)),
        )
        super().__init__(observer, nodes, (*_STARTUP_NAVIGATION, "return_single", "return_batch",
            "orphaned_confirmation", "unverified_confirmation", *pages), id=self.id)

    def validate_request(self, request):
        if not isinstance(request, AutonomousRequest) or not request.allow_free_gacha or request.goal.strip() not in self.goals:
            raise ValueError("Local batch free draw requires a configured goal and explicit free-draw permission")

    @staticmethod
    def _page(observation):
        page = _element(observation, "batch_category")
        return page.attributes if page else {}

    def _track_page(self, observation):
        page = self._page(observation)
        category, status = page.get("category"), page.get("entry")
        if status == "absent":
            if self.previous_empty and self.previous_empty[0] == category and self.previous_empty[1] < observation.frame.captured_at:
                self.cleared[category] = observation.frame.fingerprint
            self.previous_empty = (category, observation.frame.captured_at)
        else:
            self.previous_empty = None
            if status == "available":
                self.cleared.pop(category, None)
        balance = self._balance(observation)
        unclear = (status == "unknown" or observation.classified_scene == "unknown"
                   or observation.classified_scene == CATEGORY_PAGE and balance is None)
        self.unclear_frames = self.unclear_frames + 1 if unclear else 0
        if category:
            self.reached_gacha = True
        if balance is not None:
            if (observation.classified_scene == CATEGORY_PAGE and observation.overlay_state == "not_observed"
                    or self._own_confirmation(observation)):
                self._record_balance(balance)
            elif self.balance_before is not None and observation.overlay_state == "not_observed":
                self._record_balance(balance)

    @staticmethod
    def _balance(observation):
        element = _element(observation, "batch_balance")
        if element is None:
            return None
        paid = element.attributes.get("paid", "")
        return {"paid": paid} if paid.isascii() and paid.isdecimal() else None

    def _record_balance(self, balance):
        if self.balance_before is None:
            self.balance_before = balance
        elif balance != self.balance_before:
            raise WorkflowViolation("付费钻石余额与抽卡基线不一致，停止并保留提交记录")
        self.balance_after = balance

    def propose_local(self, observation):
        self._track_page(observation)
        page = observation.classified_scene
        startup = not self.reached_gacha and not self.recovering_submission and not self.unknown_input
        if startup and (wait := self.startup_wait(observation, self.unclear_frames, _STARTUP_NAVIGATION)):
            return wait
        if not self.pending and not self.unknown_input and page == "unknown" and self.unclear_frames <= 2:
            self.observation = observation
            self.node = self.last_effect = None
            return self._control("wait", "重新观察未知画面")
        decision = super().propose_local(observation)
        if (decision.move.action == "stop" and self.pending and self.pending.node.id == "inspect_balance_pool"):
            return self._control("stop", "切换卡池后未核验到普通服装池和付费钻石余额，停止抽取")
        if decision.move.action == "stop" and self.pending and self.pending.node.target in PANEL_DISMISS_TARGETS:
            return self._control("stop", "尚未确认原弹窗已关闭，保留画面并停止")
        # Only positively reidentified ordinary navigation can be retried.
        # Resource submission always remains pending until receipt or stop.
        if (decision.move.action == "stop" and self.pending and self.last_effect
                and self.last_effect.status == "no_effect"
                and self.pending.node.id != "commit_batch"
                and self.pending.waits >= self.pending.node.max_waits
                and self.visits.get(self.pending.node.id, 0) < (self.pending.node.max_visits or 2)
                and (self._matches(self.pending.node, observation) or
                     self.pending.node.id == "open_batch" and self._page(observation).get("category") == self.category_in_flight
                     and _element(observation, "batch_entry") is not None)):
            prior_effect = self.last_effect
            if self.pending.node.id == "open_batch":
                self.opened.discard(self.category_in_flight)
            self.pending = None
            self.candidates = self.entries
            decision = super().propose_local(observation)
            self.last_effect = prior_effect
        return decision

    def await_receipt(self, observation):
        self._track_page(observation)
        return super().await_receipt(observation)

    def _can_open(self, observation):
        category = self._page(observation).get("category")
        balance = self._balance(observation)
        return (category in _TABS and category not in self.opened
                and (balance is None or self.balance_before is None or balance == self.balance_before))

    def _own_confirmation(self, observation):
        target = _element(observation, "batch_confirm")
        return (observation.classified_scene == BATCH_CONFIRM and target is not None
                and target.attributes["category"] == self.category_in_flight
                and self.category_in_flight not in self.submissions and self.submitted_count is None
                and (self.category_in_flight in self.opened or self.pending is not None and self.pending.node.id == "open_batch"))

    def _can_commit(self, observation):
        if not self._own_confirmation(observation) or self.balance_before is None:
            return False
        balance = self._balance(observation)
        return balance == self.balance_before if balance is not None else self.verified_entry_balance

    def _can_switch(self, observation):
        page = self._page(observation)
        tab = _element(observation, "batch_other_tab")
        return (page.get("entry") == "absent" and page.get("category") in self.cleared and
                tab is not None and tab.attributes["category"] not in self.cleared)

    def _can_finish(self, observation):
        return (self.cleared.keys() == _TABS.keys() and self._page(observation).get("entry") == "absent"
                and self.balance_before is not None and self._balance(observation) == self.balance_before
                and all(item.get("receipt") for item in self.submissions.values()))

    def _decision(self, node, observation):
        if node.id == "observe_page":
            page = self._page(observation)
            if (page["entry"] == "absent" and page["category"] not in self.cleared or
                    (page["entry"] == "unknown" or self._balance(observation) is None) and self.unclear_frames <= 2):
                return self._control("wait", "等待当前分类的入口与付费钻石余额稳定")
        return super()._decision(node, observation)

    def goal_fields(self, decision, observation):
        if self.node and self.node.id == "commit_batch":
            attrs = observation.element("batch_confirm").attributes
            units = int(attrs["count"])
            cost = ActionCost(premium_currency=0, tickets=0, money_minor=0, draw_count=units, free_remaining=units,
                              scope_id="batch:" + attrs["category"], visible_evidence=f"批量确认框明确显示免费{units}次")
            return {"operation": "free_gacha", "cost": cost.model_dump()}
        fields = super().goal_fields(decision, observation)
        fields["cost"] = ActionCost(premium_currency=None, tickets=None, money_minor=None, draw_count=0,
                                   free_remaining=None, scope_id=None, visible_evidence="").model_dump()
        return fields

    def action_dispatched(self, node):
        super().action_dispatched(node)
        if node.id == "open_batch":
            self.category_in_flight = self._page(self.observation)["category"]
            self.submitted_count = None
            self.opened.add(self.category_in_flight)
        elif node.id == "commit_batch":
            self.submitted_count = self.observation.element("batch_confirm").attributes["count"]
        elif node.id == "switch_category":
            self.switching_to = self.observation.element("batch_other_tab").attributes["category"]

    def transition_observed(self, node):
        super().transition_observed(node)
        if node.id == "open_batch":
            # A restored navigation may first be confirmed by the current dialog.
            self.opened.add(self.category_in_flight)
        elif node.id == "commit_batch":
            self.recovering_submission = False

    def effect(self, observation):
        effect = super().effect(observation)
        effect = startup_effect(self.pending, observation, effect, _STARTUP_NAVIGATION, self.closing_signature)
        if not effect:
            return None
        node = self.pending.node.id
        page = self._page(observation)
        if node == "open_batch" and observation.classified_scene == BATCH_CONFIRM:
            category = observation.element("batch_confirm").attributes["category"]
            status = "transition_verified" if category == self.category_in_flight else "unexpected"
        elif node == "inspect_balance_pool" and page:
            if page["category"] != "costume":
                status = "unexpected"
            elif page.get("layout") == "ordinary" and self._balance(observation) is not None:
                status = "transition_verified"
            else:
                status = "no_effect"
        elif node == "switch_category" and page:
            # On ordinary pools the selected tab can appear before the paid balance.
            # Allow the HUD to paint, then use the free dialog if it remains unreadable.
            hud_loading = (page.get("layout") == "ordinary" and self._balance(observation) is None
                           and self.pending.waits < 2)
            status = "transition_verified" if page["category"] == self.switching_to and not hud_loading else "no_effect"
        elif node == "return_batch" and page and self.category_in_flight:
            status = "transition_verified" if page["category"] == self.category_in_flight else "unexpected"
        elif node == "commit_batch" and observation.classified_scene == BATCH_ANIMATION:
            status = "no_effect"
        elif node == "commit_batch" and page:
            skipped = self.submissions.get(self.category_in_flight, {}).get("animation_skips")
            status = ("unexpected" if page["category"] != self.category_in_flight else
                      "transition_verified" if not skipped and page["entry"] == "absent" and page["category"] in self.cleared
                      and self._balance(observation) == self.balance_before else "no_effect")
        elif node == "commit_batch" and observation.classified_scene == BATCH_RESULT:
            result = _element(observation, "batch_result_back")
            # Card count is auxiliary. The positively recognized result page
            # and unchanged paid balance establish the receipt together.
            status = "transition_verified" if result and self._balance(observation) == self.balance_before else "no_effect"
        else:
            return effect
        return effect.model_copy(update={"status": status})

    def reserve_input(self, log, observation):
        if self.node.id not in {"open_batch", "commit_batch"}:
            return
        if self.node.id == "open_batch":
            category = self._page(observation)["category"]
            if category in self.submissions:
                raise WorkflowViolation("该分类已有持久批量提交记录，停止重复提交")
            balance = self._balance(observation)
            self.verified_entry_balance = balance is not None
            if balance is not None:
                self._record_balance(balance)
            self.category_in_flight = category
            self.submitted_count = None
            return
        attrs = observation.element("batch_confirm").attributes
        category = attrs["category"]
        if not self._can_commit(observation):
            raise WorkflowViolation("已有提交或缺少资源基线，不能再次确认免费抽卡")
        self.category_in_flight, self.submitted_count = category, attrs["count"]
        self.submissions[category] = dict(count=int(attrs["count"]), run=str(log.path.resolve()),
            frame=observation.frame.fingerprint, balance_before=dict(self.balance_before), receipt=None)

    def context(self):
        return {**super().context(), "cleared_categories": dict(self.cleared),
                "coverage_complete": self.completion_outcome is not None, **self.state_context()}
