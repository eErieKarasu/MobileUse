"""Local daily batch draw, scoped to the selected BrownDust2 category."""
import json
import os
import re

from games.browndust2.autonomy import ActionCost, AutonomousRequest
from games.browndust2.gacha_batch_result import result_cards
from games.browndust2.gacha_perception import (
    CONFIRM_FREE, HOME, HOME_PROMO, RESULT, UNVERIFIED_CONFIRMATION, GachaObserver,
    _POOL_HEADER, _POOL_PAGE_HEADERS, _RECORD, _TABS, _brightness, _centered_control, _inside, _unique, _white_arrow,
)
from perception.observation import Evidence, FrameInfo, ObservationError, ScreenObservation, VisualElement
from perception.text import normalized_text
from perception.types import Box
from tasks.graph import GraphWorkflow, Node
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


def _fraction(image, region, predicate):
    patch = image.crop(region)
    pixels = patch.load()
    return sum(predicate(*pixels[x, y]) for y in range(patch.height) for x in range(patch.width)) / (patch.width * patch.height)


def _blue(red, green, blue):
    return blue >= 110 and blue >= red + 45 and blue >= green + 18


def _element(observation, key):
    return next((item for item in observation.elements if item.key == key), None)


class BatchGachaObserver(GachaObserver):
    def _classify(self, screen, spans, deadline):
        image = screen.image()
        gray = image.convert("L")
        frame = FrameInfo.from_screen(screen)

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
                                     evidence=evidence, elements=list(elements))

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
            single = _unique(spans, (480, 2400, 1160, 2550), "抽1次", .65)
            if glow[category] >= .22 and glow[other] <= .12 and single:
                entry_label = _unique(spans, _ENTRY_REGION, _ENTRY_LABELS.__contains__, .8)
                dark = _fraction(image, _ENTRY_REGION, lambda r, g, b: max(r, g, b) <= 55)
                status = "unknown"
                controls = []
                entry_evidence = []
                if entry_label and _fraction(image, _ENTRY_REGION, _blue) >= .06:
                    status = "available"
                    entry_evidence = [ocr(entry_label), visual(_ENTRY, "蓝色批量免费按钮")]
                    controls.append(button("batch_entry", _ENTRY, {"category": category}, entry_evidence))
                elif dark >= .985 and not any(_inside(span, (465, 2470, 1170, 2620)) and
                                              normalized_text(span.text) in {"免费1次", "免費1次"} for span in spans):
                    status = "absent"
                    entry_evidence = [visual(_ENTRY, "页脚入口区域已恢复为空")]
                category_evidence = [ocr(header), ocr(record), ocr(single), *entry_evidence]
                controls.append(VisualElement(id="batch_category", key="batch_category", role="text",
                    name=header.text, bounds=header.bounds, attributes={"category": category, "entry": status},
                    evidence=category_evidence))
                region, label = _TABS[other]
                tab = _unique(spans, region, label, .5)
                if tab and _brightness(gray, tab) >= 130:
                    controls.append(button("batch_other_tab", _centered_control(tab, 146, 124, -45),
                                           {"category": other}, [ocr(tab), ocr(header)]))
                return scene(CATEGORY_PAGE, category_evidence, controls)

        # Some versions return directly to the category. A separate summary
        # must show both its title and the complete result counter.
        # The live portrait summary has no title: use its repeated card frames,
        # resource HUD, progress row, white canvas, and return control together.
        paid_label = _unique(spans, (1140, 195, 1280, 285), {"付费", "付費"}.__contains__, .8)
        free_label = _unique(spans, (1360, 195, 1510, 285), {"免费", "免費"}.__contains__, .8)
        diamonds = _unique(spans, (1498, 195, 1690, 285), re.compile(r"[0-9,]+").fullmatch, .8)
        tickets = _unique(spans, (1740, 195, 1880, 285), re.compile(r"[0-9,]+").fullmatch, .8)
        progress = _unique(spans, (780, 2200, 1160, 2360), lambda text: re.fullmatch(r"[0-9]{1,3}/100(?:[?③3])?", text), .8)
        has_draw_control = any(_inside(span, (200, 2350, 1700, 2750)) and
                              re.search(r"抽[0-9]+次|确认|確認|购买|購買", normalized_text(span.text)) for span in spans)
        white = all(_fraction(image, region, lambda r, g, b: min(r, g, b) >= 180) >= .95
                    for region in ((150, 400, 600, 850), (1350, 400, 1750, 850), (350, 2400, 1550, 2750)))
        if (paid_label and free_label and diamonds and tickets and progress and not record and not has_draw_control
                and white and _white_arrow(gray) and (cards := result_cards(image))):
            bounds = Box(left=58, top=2826, right=153, bottom=2899)
            facts = {"count": str(len(cards)), "diamonds": normalized_text(diamonds.text),
                     "tickets": normalized_text(tickets.text), "progress": normalized_text(progress.text).split("/")[0]}
            card_evidence = [visual(box, f"批量结果卡框，相关分数{score:.3f}") for box, score in cards]
            target = button("batch_result_back", bounds, facts,
                            [*card_evidence, ocr(progress), visual(bounds, "结果页左下返回箭头")])
            return scene(BATCH_RESULT, [ocr(span) for span in (paid_label, free_label, diamonds, tickets, progress)], [target])
        result = _unique(spans, (320, 160, 1580, 720), _RESULT_TITLES.__contains__, .8)
        count = _unique(spans, (100, 2210, 880, 2780), re.compile(r"[1-9][0-9]?/[1-9][0-9]?").fullmatch, .8)
        if result and count and not record and _white_arrow(gray):
            current, total = normalized_text(count.text).split("/")
            if current == total:
                bounds = Box(left=58, top=2826, right=153, bottom=2899)
                target = button("batch_result_back", bounds, {"count": total},
                                [ocr(result), ocr(count), visual(bounds, "结果页左下返回箭头")])
                return scene(BATCH_RESULT, [ocr(result), ocr(count)], [target])
        return super()._classify(screen, spans, deadline)


class BatchFreeDrawWorkflow(GraphWorkflow):
    id = "browndust2-free-draw-v1"
    local_verification = True

    def __init__(self, observer, goals):
        self.goals = goals
        self.cleared = {}
        self.previous_empty = None
        self.opened = set()
        self.category_in_flight = None
        self.submitted_count = None
        self.switching_to = None
        self.unclear_frames = 0
        pages = ("finish", "open_batch", "switch_category", "observe_page")
        confirm_nodes = ("commit_batch", "unverified_confirmation")
        nodes = (
            Node("close_promo", HOME_PROMO, "back", "关闭已识别的通行证弹窗",
                 overlays=("present",), next=("open_gacha",)),
            Node("open_gacha", HOME, "tap", "打开抽抽乐", target="open_gacha", next=pages, max_waits=8),
            Node("return_single", RESULT, "tap", "从单抽结果页返回抽抽乐", target="result_back", next=pages),
            Node("open_batch", CATEGORY_PAGE, "tap", "打开当前分类的批量免费确认框",
                 target="batch_entry", next=confirm_nodes, max_waits=5,
                 when=lambda flow, obs: flow._page(obs)["category"] not in flow.opened),
            Node("commit_batch", BATCH_CONFIRM, "tap", "确认当前分类的批量免费抽取",
                 target="batch_confirm", overlays=("present",), next=("return_batch", *pages), max_waits=12,
                 when=lambda flow, obs: flow._can_commit(obs),
                 expected="本分类显示批量抽取结果，或回到已加载的同分类且批量免费入口消失"),
            Node("unverified_confirmation", UNVERIFIED_CONFIRMATION, "stop", "批量确认框的费用或次数无法核验",
                 overlays=("present",)),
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
        super().__init__(observer, nodes, ("close_promo", "open_gacha", "return_single", "return_batch",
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
        unclear = status == "unknown" or observation.classified_scene == "unknown"
        self.unclear_frames = self.unclear_frames + 1 if unclear else 0

    def propose_local(self, observation):
        self._track_page(observation)
        if (not self.pending and not self.unknown_input and observation.classified_scene == "unknown"
                and self.unclear_frames <= 2):
            self.observation = observation
            self.node = self.last_effect = None
            return self._control("wait", "等待识别抽抽乐页面")
        return super().propose_local(observation)

    def await_receipt(self, observation):
        self._track_page(observation)
        return super().await_receipt(observation)

    def _can_commit(self, observation):
        target = _element(observation, "batch_confirm")
        return target and target.attributes["category"] == self.category_in_flight and self.submitted_count is None

    def _can_switch(self, observation):
        page = self._page(observation)
        tab = _element(observation, "batch_other_tab")
        return (page.get("entry") == "absent" and page.get("category") in self.cleared and
                tab is not None and tab.attributes["category"] not in self.cleared)

    def _can_finish(self, observation):
        return self.cleared.keys() == _TABS.keys() and self._page(observation).get("entry") == "absent"

    def _decision(self, node, observation):
        if node.id == "observe_page":
            page = self._page(observation)
            if (page["entry"] == "absent" and page["category"] not in self.cleared or
                    page["entry"] == "unknown" and self.unclear_frames <= 2):
                return self._control("wait", "等待当前分类的批量免费入口稳定")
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
        if node.id == "open_batch":
            self.category_in_flight = self._page(self.observation)["category"]
            self.submitted_count = None
            self.opened.add(self.category_in_flight)
        elif node.id == "commit_batch":
            self.submitted_count = self.observation.element("batch_confirm").attributes["count"]
        elif node.id == "switch_category":
            self.switching_to = self.observation.element("batch_other_tab").attributes["category"]

    def effect(self, observation):
        effect = super().effect(observation)
        if not effect:
            return None
        node = self.pending.node.id
        page = self._page(observation)
        if node == "switch_category" and page:
            status = "transition_verified" if page["category"] == self.switching_to else "no_effect"
        elif node == "return_batch" and page and self.category_in_flight:
            status = "transition_verified" if page["category"] == self.category_in_flight else "unexpected"
        elif node == "commit_batch" and page:
            status = ("unexpected" if page["category"] != self.category_in_flight else
                      "transition_verified" if page["entry"] == "absent" and page["category"] in self.cleared else "no_effect")
        elif node == "commit_batch" and observation.classified_scene == BATCH_RESULT:
            result = _element(observation, "batch_result_back")
            status = "transition_verified" if result and result.attributes["count"] == self.submitted_count else "no_effect"
        else:
            return effect
        return effect.model_copy(update={"status": status})

    def reserve_input(self, log, observation):
        if self.node.id not in {"open_batch", "commit_batch"}:
            return
        if self.node.id == "open_batch":
            category = self._page(observation)["category"]
            if (log.path.parent / f".free-batch-{category}.json").exists():
                raise WorkflowViolation("该分类今天已有批量提交记录，停止重复提交")
            return
        attrs = observation.element("batch_confirm").attributes
        path = log.path.parent / f".free-batch-{attrs['category']}.json"
        try:
            with path.open("x", encoding="utf-8") as handle:
                json.dump(dict(run=log.path.name, count=int(attrs["count"]), frame=observation.frame.fingerprint), handle)
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError as exc:
            raise WorkflowViolation("该分类今天已有批量提交记录，停止重复提交") from exc

    def context(self):
        return {**super().context(), "cleared_categories": dict(self.cleared),
                "coverage_complete": self.completion_outcome is not None}
