"""Run the shipped fixed draw through the task entry on a synthetic portrait UI."""
from io import BytesIO
import json
from pathlib import Path
import shutil

from PIL import Image, ImageDraw
import pytest

from core.planning import EffectAssessment, PlanProposal, Subgoal
from app_automation.config import load_game
from app_automation.apps.browndust2.autonomy import ActionCost, AutonomousDecision, AutonomousGuard, AutonomousRequest
from app_automation.apps.browndust2.gacha_perception import GachaObserver
from models.base import Reply
from perception.observation import FrameInfo
from perception.screenshot import Screenshot
from perception.text import TextResult, TextSpan
from perception.types import Box
from core.settings import Limits, Settings, TargetingSettings
from tasks.runner import run_tasks


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "com.neowizgames.game.browndust2"
GOAL = "帮我完成每日免费抽卡"
SCOPE = "试验服装Pickup池"


def text(label, left, top, right, bottom):
    return TextSpan(text=label, score=1.0, bounds=Box(left=left, top=top, right=right, bottom=bottom))


HOME = [text("抽抽乐", 120, 2340, 240, 2385), text("任务", 1245, 2340, 1315, 2385),
        text("活动", 1680, 2340, 1750, 2385), text("返回战场", 1260, 2870, 1440, 2925)]
POOL = [text("抽抽乐记录", 1615, 120, 1840, 170), text("抽抽乐点数", 420, 1955, 630, 2000),
        text("试验服装Pickup", 390, 1300, 740, 1360), text("抽1次", 905, 2460, 1040, 2510),
        text("免费1次", 910, 2525, 1050, 2568)]
CONFIRM = [text("确认抽抽乐", 808, 1320, 1096, 1380), text("是否抽取抽抽乐？", 795, 1415, 1090, 1460),
           text("可免费进行1次。", 803, 1472, 1088, 1535), text("免费1次", 869, 1555, 1035, 1605),
           text("取消", 710, 1700, 795, 1745), text("购买", 1108, 1700, 1189, 1745)]
RESULT = [text("ELEMENT TY", 52, 595, 224, 635), text("抽抽乐点数", 666, 2380, 868, 2430),
          text("0", 979, 2378, 1017, 2426), text("1", 1179, 2381, 1201, 2423),
          text("抽1次", 924, 2574, 1058, 2634)]
CONFLICT = text("抽卡券1", 850, 1625, 1060, 1650)


class PortraitUI:
    fingerprint = "test-portrait-ocr"

    def __init__(self, initial="home", *, conflict=False, change_after_review=False, next_scope=None,
                 result_price="ticket"):
        self.phase = initial
        self.conflict = conflict
        self.change_after_review = change_after_review
        self.scope = SCOPE
        self.next_scope = next_scope
        self.result_price = result_price
        self.inputs = []
        self.frame_variant = 0
        self.frames = {}
        self.spans = {}

    def set_deadline(self, deadline):
        pass

    def assert_foreground(self, package):
        assert package == PACKAGE

    def wait(self, seconds):
        pass

    def screenshot(self):
        key = (self.phase, self.scope, self.frame_variant)
        if key not in self.frames:
            image = Image.new("RGB", (1904, 3040), (225, 225, 225))
            draw = ImageDraw.Draw(image)
            draw.text((20, 20), self.phase, fill="black")
            draw.point((40, 60), fill="black" if self.scope == SCOPE else "blue")
            draw.point((41, 60), fill=(self.frame_variant, 0, 0))
            if self.phase == "pool":
                draw.rectangle((763, 2448, 1181, 2583), fill=(80, 192, 255))
            elif self.phase == "result" and self.result_price != "unknown":
                draw.rectangle((895, 2649, 945, 2673), fill=(139, 27, 21))
            output = BytesIO()
            image.save(output, format="PNG")
            self.frames[key] = output.getvalue()
        screen = Screenshot.from_png(self.frames[key])
        spans = {"home": HOME, "pool": POOL, "confirm": CONFIRM, "result": RESULT}[self.phase]
        if self.phase == "pool" and self.scope != SCOPE:
            spans = [span if span != POOL[2] else span.model_copy(update={"text": self.scope.removesuffix("池")})
                     for span in spans]
        if self.phase == "result" and self.result_price == "free":
            spans = [*spans, text("免费1次", 930, 2640, 1070, 2680)]
        self.spans[screen.fingerprint] = [*spans, CONFLICT] if self.phase == "confirm" and self.conflict else spans
        return screen

    def recognize(self, screen, timeout):
        return TextResult(frame=FrameInfo.from_screen(screen), producer=self.fingerprint,
                          spans=self.spans[screen.fingerprint], elapsed_ms=0)

    def tap(self, x, y):
        region, successor = {
            "home": ((115, 2220, 245, 2385), "pool"),
            "pool": ((765, 2450, 1180, 2583), "confirm"),
            "confirm": ((965, 1685, 1340, 1765), "result"),
        }[self.phase]
        assert region[0] <= x <= region[2] and region[1] <= y <= region[3]
        self.inputs.append(self.phase)
        self.phase = successor

    def back(self):
        assert self.phase == "result" and self.next_scope
        self.inputs.append("next_pool")
        self.scope, self.next_scope = self.next_scope, None
        self.phase = "pool"


class PriceRecheckUI(PortraitUI):
    def __init__(self, prices, crop_prices):
        super().__init__("pool")
        self.prices = prices
        self.crop_prices = crop_prices
        self.crop_calls = []
        self.pool_captures = 0
        self.change_at_review = None

    def screenshot(self):
        if self.phase != "pool":
            return super().screenshot()
        self.pool_captures += 1
        self.frame_variant = self.pool_captures
        if self.pool_captures == 2 and self.change_at_review == "pool":
            self.scope = "另一服装Pickup池"
        screen = super().screenshot()
        spans = self.spans[screen.fingerprint][:-1]
        if self.pool_captures == 2 and self.change_at_review == "overlay":
            spans.extend(CONFIRM)
        price = self.prices.get(self.pool_captures, POOL[-1])
        self.spans[screen.fingerprint] = [*spans, price] if price else spans
        return screen

    def recognize_region(self, screen, bounds, timeout):
        assert bounds.fits(screen.width, screen.height) and timeout > 0
        self.crop_calls.append(self.pool_captures)
        price = self.crop_prices.get(self.pool_captures)
        return TextResult(frame=FrameInfo.from_screen(screen), producer=self.fingerprint + ":crop-resize",
                          spans=[price] if price else [], elapsed_ms=0)


def cost(scope=None):
    return ActionCost(premium_currency=0 if scope else None, tickets=0 if scope else None,
                      money_minor=0 if scope else None, draw_count=1 if scope else 0,
                      free_remaining=1 if scope else None, scope_id=scope,
                      visible_evidence="当前按钮明确显示免费1次" if scope else "")


class FixtureModel:
    def __init__(self, ui):
        self.ui = ui
        self.planner_phases = []
        self.reviews = []

    def review(self, screen, decision, context, timeout):
        pending = context["autonomy"]["pending_action"]
        if pending:
            phase = pending["resource_stage"]["phase"]
            seen = (self.ui.phase == "confirm" and not self.ui.conflict if phase == "prepare" else
                    self.ui.phase == "result")
            assessment = EffectAssessment(action_id=pending["id"], outcome="observed" if seen else "no_effect",
                                          subgoal_complete=seen and phase == "commit", evidence=self.ui.phase)
            operation, claim = "observe", cost()
        else:
            assert self.ui.phase in {"pool", "confirm"}
            phase = "prepare" if self.ui.phase == "pool" else "commit"
            assessment = EffectAssessment(action_id=None, outcome="none", subgoal_complete=False, evidence="")
            operation, claim = "free_gacha", cost(self.ui.scope)
            if phase == "commit" and self.ui.change_after_review:
                self.ui.conflict = True
        stage = context["workflow_resource"]
        assert (stage["phase"], stage["key"], bool(stage.get("reviewing_receipt"))) == (
            phase, self.ui.scope, bool(pending))
        self.reviews.append((phase, pending is not None))
        guard = AutonomousGuard(allow=True, screen_safe=True, target_safe=True, risks=[],
            resource="free" if operation == "free_gacha" else "none", reason="Fixture current frame",
            completion_verified=False, same_page=True, target_unchanged=True, background_only_change=False,
            within_goal=True, operation=operation, cost=claim, previous_effect=assessment,
            coverage=None, remaining_free_draws=None)
        return Reply(guard.model_dump_json(), 0, {})

    def plan_task(self, screen, context, timeout):
        self.planner_phases.append(self.ui.phase)
        assert self.ui.phase in {"pool", "result"}
        assert context["workflow_recovery"]["navigation_only"]
        assert context["autonomy"]["observed"].get("free_gacha", 0) == self.ui.inputs.count("confirm")
        assert context["autonomy"]["resource_transaction"] is None
        assert context["autonomy"]["pending_action"] is None
        plan = PlanProposal(subgoals=[Subgoal(id="coverage", goal="检查其他免费机会",
            expected_evidence="其他卡池的免费次数已核对")], active_subgoal="coverage", revision_reason="检查覆盖范围")
        navigating = self.ui.next_scope is not None
        turn = AutonomousDecision(move={"action": "back" if navigating else "stop", "args": {}},
            reason="查看另一卡池" if navigating else "其他免费机会尚未核验",
            observation="单池结果", target="", target_bounds=None, confidence=.99, risks=[],
            completion_evidence="", plan=plan, operation="navigation" if navigating else "none", cost=cost(),
            expected_effect="出现另一卡池" if navigating else "",
            previous_effect=EffectAssessment(action_id=None, outcome="none", subgoal_complete=False, evidence=""))
        return Reply(turn.model_dump_json(), 0, {})


def run_fixture(tmp_path, monkeypatch, ui, *, goal=GOAL, allowed=True, max_draws=1, max_steps=15,
                targeting_ocr=False):
    monkeypatch.setattr("app_automation.apps.browndust2.gacha.RapidOcrTextBackend", lambda: ui)
    shutil.copytree(ROOT / "apps/browndust2/prompts", tmp_path / "apps/browndust2/prompts")
    model = FixtureModel(ui)
    targeting = TargetingSettings(ocr_worker="unused-swift-worker" if targeting_ocr else None)
    result = run_tasks(ui, model, model, Settings(limits=Limits(settle_seconds=0, max_steps=max_steps), targeting=targeting),
        load_game(ROOT / "apps", "browndust2"), "browndust2", tmp_path / "logs", project_root=tmp_path,
        autonomous_request=AutonomousRequest(goal=goal, allow_free_gacha=allowed, max_free_draws=max_draws),
        local_workflow=True)[0]
    return result, model


def test_known_fixed_draw_reserves_and_settles_once_then_hands_off(tmp_path, monkeypatch):
    ui = PortraitUI()
    result, model = run_fixture(tmp_path, monkeypatch, ui, targeting_ocr=True)
    assert result["status"] == "stopped" and "其他免费机会尚未核验" in result["reason"]
    assert ui.inputs == ["home", "pool", "confirm"] and model.planner_phases == ["result"]
    assert model.reviews == [("prepare", False), ("prepare", True), ("commit", False), ("commit", True)]
    ledger = result["autonomy"]
    assert ledger["attempted"] == ledger["observed"] == {"free_gacha": 1}
    assert ledger["spent"] == {"diamonds": 0, "draw_tickets": 0, "cash_minor": 0}
    stages = [record["resource_stage"] for record in ledger["journal"] if "resource_stage" in record]
    assert [stage["phase"] for stage in stages] == ["prepare", "commit"]
    assert len({(stage["id"], stage["key"]) for stage in stages}) == 1 and stages[0]["key"] == SCOPE


@pytest.mark.parametrize("header", ["装备抽抽乐", "服装抽抽乐", None])
def test_dim_equipment_title_needs_a_visible_matching_page_header(header):
    ui = PortraitUI("pool")
    ui.scope = "试验专用装备Pickup池"
    original = ui.screenshot()
    image = original.image()
    ImageDraw.Draw(image).rectangle((390, 1300, 739, 1359), fill=(125, 125, 125))
    output = BytesIO()
    image.save(output, format="PNG")
    screen = Screenshot.from_png(output.getvalue())
    spans = list(ui.spans[original.fingerprint])
    if header:
        spans.append(text(header, 145, 200, 450, 270))
    ui.spans[screen.fingerprint] = spans

    observation = GachaObserver(ui).observe(screen)
    if header == "装备抽抽乐":
        assert observation.element("pool_identity").attributes["price_status"] == "free"
    else:
        assert observation.classified_scene == "unknown"


def test_price_recovers_in_same_pool_before_independent_review(tmp_path, monkeypatch):
    noisy_price = POOL[-1].model_copy(update={"text": "免费1次・", "score": .3})
    ui = PriceRecheckUI({2: None, 3: noisy_price, 4: None, 5: None}, {4: POOL[-1], 5: POOL[-1]})
    result, model = run_fixture(tmp_path, monkeypatch, ui)
    assert ui.inputs == ["pool", "confirm"] and ui.crop_calls == [2, 3, 4, 5]
    assert model.reviews == [("prepare", False), ("prepare", True), ("commit", False), ("commit", True)]
    assert result["autonomy"]["attempted"] == result["autonomy"]["observed"] == {"free_gacha": 1}
    events = [json.loads(line) for line in (Path(result["log_dir"]) / "actions.jsonl").read_text().splitlines()]
    retries = [event for event in events if event["event"] == "workflow_observation_recheck"]
    assert [(event["phase"], event["attempt"]) for event in retries] == [("_review", 1), ("_review", 2)]
    assert len({event["frame_fingerprint"] for event in retries}) == 2
    assert retries[0]["source_screenshot"] == "step_001_review.png"
    assert retries[0]["screenshot"] == retries[1]["source_screenshot"] == "step_001_review_retry_1.png"
    for retry in retries:
        image = Path(result["log_dir"]) / retry["screenshot"]
        assert retry["status"] == "observed"
        assert Screenshot.from_png(image.read_bytes()).fingerprint == retry["retry_frame_fingerprint"]
    assert next(event["screenshot"] for event in events if event["event"] == "guard") == "step_001_review_retry_2.png"


@pytest.mark.parametrize("change", ["抽卡券1", "钻石90", "免费2次", "overlay", "pool"])
def test_price_review_rejects_changed_preconditions_without_retry(tmp_path, monkeypatch, change):
    ui = PriceRecheckUI({2: None}, {2: POOL[-1]})
    if change in {"overlay", "pool"}:
        ui.change_at_review = change
    else:
        ui.prices[2] = POOL[-1].model_copy(update={"text": change})
    result, model = run_fixture(tmp_path, monkeypatch, ui, max_steps=1)
    assert result["replans"] == 1 and not result["autonomy"]["attempted"]
    assert ui.crop_calls == ([2] if change == "pool" else [])
    assert ui.pool_captures == 2 and not ui.inputs and not model.reviews


def test_unreadable_final_price_cannot_use_earlier_approval(tmp_path, monkeypatch):
    ui = PriceRecheckUI({2: None, 3: None, 4: None, 5: None}, {3: POOL[-1]})
    result, model = run_fixture(tmp_path, monkeypatch, ui, max_steps=1)
    assert result["replans"] == 1 and not result["autonomy"]["attempted"]
    assert ui.pool_captures == 5 and ui.crop_calls == [2, 3, 4, 5]
    assert not ui.inputs and model.reviews == [("prepare", False)]


@pytest.mark.parametrize("budget", [1, 2])
def test_handoff_can_resume_in_another_pool_with_same_budget(tmp_path, monkeypatch, budget):
    second = "另一服装Pickup池"
    ui = PortraitUI(next_scope=second)
    result, model = run_fixture(tmp_path, monkeypatch, ui, max_draws=budget)
    assert result["status"] == "stopped"
    ledger = result["autonomy"]
    assert ledger["attempted"] == ledger["observed"] == {"free_gacha": budget}
    stages = [record["resource_stage"]["key"] for record in ledger["journal"] if "resource_stage" in record]
    if budget == 2:
        assert "其他免费机会尚未核验" in result["reason"]
        assert ui.inputs == ["home", "pool", "confirm", "next_pool", "pool", "confirm"]
        assert model.planner_phases == ["result", "result"] and stages == [SCOPE, SCOPE, second, second]
    else:
        assert "budget exhausted" in result["reason"]
        assert ui.inputs == ["home", "pool", "confirm", "next_pool"]
        assert model.planner_phases == ["result"] and stages == [SCOPE, SCOPE]


def test_conflicting_confirmation_preserves_pending_without_submitting(tmp_path, monkeypatch):
    ui = PortraitUI("pool", conflict=True)
    result, model = run_fixture(tmp_path, monkeypatch, ui)
    assert result["status"] == "stopped" and ui.inputs == ["pool"] and not model.planner_phases
    ledger = result["autonomy"]
    assert ledger["resource_transaction"]["state"] == "preparing"
    assert ledger["pending_action"]["resource_stage"]["phase"] == "prepare" and not ledger["observed"]


@pytest.mark.parametrize("price", ["free", "unknown"])
def test_result_with_free_or_unknown_price_cannot_settle_the_draw(tmp_path, monkeypatch, price):
    ui = PortraitUI("pool", result_price=price)
    result, model = run_fixture(tmp_path, monkeypatch, ui)
    assert ui.inputs == ["pool", "confirm"]
    assert model.reviews == [("prepare", False), ("prepare", True), ("commit", False)]
    ledger = result["autonomy"]
    assert not ledger["observed"] and ledger["resource_transaction"]["state"] == "submitting"


def test_price_change_after_commit_review_cannot_use_stale_approval(tmp_path, monkeypatch):
    ui = PortraitUI("pool", change_after_review=True)
    result, model = run_fixture(tmp_path, monkeypatch, ui)
    assert result["status"] == "stopped" and result["replans"] == 1
    assert ui.inputs == ["pool"] and model.reviews[-1] == ("commit", False)
    assert result["autonomy"]["resource_transaction"]["state"] == "ready"
    assert not result["autonomy"]["observed"]


def test_orphaned_confirmation_cannot_be_committed(tmp_path, monkeypatch):
    ui = PortraitUI("confirm")
    result, model = run_fixture(tmp_path, monkeypatch, ui)
    assert result["status"] == "stopped" and "没有本轮打开记录" in result["reason"]
    assert not ui.inputs and not model.planner_phases and not model.reviews


@pytest.mark.parametrize("goal, allowed", [(GOAL, False), ("领取邮箱奖励", True)])
def test_fixed_draw_binding_requires_specific_goal_and_authorization(tmp_path, monkeypatch, goal, allowed):
    ui = PortraitUI()
    with pytest.raises(ValueError, match="goal alias and explicit free-draw permission"):
        run_fixture(tmp_path, monkeypatch, ui, goal=goal, allowed=allowed)
    assert not ui.frames and not (tmp_path / "logs").exists()


class CardStripUI(PortraitUI):
    def __init__(self, *, scroll=False, stale=False):
        super().__init__()
        self.category, self.selected, self.offset = "costume", 1, 0
        self.scroll_enabled = scroll
        self.stale_title = stale
        self.pools = {
            "costume": [
                ("首场服装Pickup池", "paid" if scroll else "free"),
                ("次场服装Pickup池", "paid" if scroll else "free"),
                ("尾场服装Pickup池", "paid"),
            ],
            "equipment": [("初始装备Pickup池", "paid" if scroll else "free")],
        }
        if scroll:
            self.pools["costume"].extend([("第四服装Pickup池", "paid"), ("新场服装Pickup池", "paid")])
        self.scope = self.pools[self.category][0][0]

    def screenshot(self):
        if self.phase not in {"pool", "result"}:
            return super().screenshot()
        key = self.phase, self.category, self.selected, self.offset
        if key not in self.frames:
            image = Image.new("RGB", (1904, 3040), (40, 40, 40))
            draw = ImageDraw.Draw(image)
            draw.text((20, 20), str(key), fill="white")
            if self.phase == "pool":
                draw.rectangle((763, 2448, 1181, 2583), fill=(80, 192, 255))
                left = (78, 481, 884, 1287)[self.selected - 1]
                for y in (2142, 2311):
                    draw.line((left + 22, y, left + 121, y), fill=(215, 165, 80), width=2)
                if self.category == "costume" and self.offset == 0 and self.selected != 3:
                    draw.rectangle((1243, 2138, 1270, 2163), fill=(195, 60, 50))
                    draw.point((1259, 2150), fill="white")
            else:
                draw.line([(111, 2845), (102, 2853), (94, 2863), (103, 2873), (110, 2883)],
                          fill="white", width=4)
                draw.rectangle((895, 2649, 945, 2673), fill=(139, 27, 21))
            spans = self._pool_spans() if self.phase == "pool" else RESULT
            for span in spans:
                b = span.bounds
                draw.rectangle((b.left, b.top, b.right, b.bottom), fill="white")
            output = BytesIO()
            image.save(output, format="PNG")
            self.frames[key] = output.getvalue()
        screen = Screenshot.from_png(self.frames[key])
        self.spans[screen.fingerprint] = self._pool_spans() if self.phase == "pool" else RESULT
        return screen

    def _pool_spans(self):
        visible = self.pools[self.category][self.offset:self.offset + 4]
        spans = [*POOL[:2], text(self.scope.removesuffix("池"), 390, 1300, 740, 1360), POOL[3]]
        status = self.pools[self.category][self.offset + self.selected - 1][1]
        spans.append(POOL[4] if status == "free" else text("抽卡券1", 910, 2525, 1050, 2568))
        for i, _ in enumerate(visible):
            left = (78, 481, 884, 1287)[i]
            spans.append(text(f"{i}拥有", left + 250, 2260, left + 363, 2290))
        if self.scroll_enabled and self.category == "costume" and not self.offset:
            spans.append(text("D-3", 1730, 2155, 1780, 2185))
        spans.extend([text("服装", 1550, 2885, 1648, 2934), text("装备", 1736, 2885, 1825, 2934)])
        return spans

    def tap(self, x, y):
        if self.phase == "result" and x < 160 and y > 2800:
            self.inputs.append("return_result")
            self.phase = "pool"
            rows = self.pools[self.category]
            index = self.offset + self.selected - 1
            rows[index] = (self.scope, "paid")
        elif self.phase == "pool" and 2142 <= y <= 2313:
            index = next(i for i, left in enumerate((78, 481, 884, 1287), 1) if left <= x < left + 387)
            self.inputs.append(f"select_{index}")
            self.selected = index
            if not self.stale_title:
                self.scope = self.pools[self.category][self.offset + index - 1][0]
        elif self.phase == "pool" and y > 2800:
            assert x > 1695 and self.category == "costume"
            self.inputs.append("equipment")
            self.category, self.selected, self.offset = "equipment", 1, 0
            self.scope = self.pools["equipment"][0][0]
        else:
            super().tap(x, y)

    def swipe(self, x1, y1, x2, y2, duration):
        assert self.phase == "pool" and self.scroll_enabled and x2 < x1 and y2 == y1 and not self.offset
        self.inputs.append("swipe")
        self.offset = 1
        self.selected -= 1


def test_existing_result_page_can_return_without_recording_a_new_draw(tmp_path, monkeypatch):
    ui = CardStripUI()
    ui.phase = "result"
    result, model = run_fixture(tmp_path, monkeypatch, ui, max_steps=1)
    assert ui.inputs == ["return_result"] and not model.reviews
    assert not result["autonomy"]["attempted"] and not result["autonomy"]["observed"]


def test_local_strip_checks_marked_and_unmarked_slots_then_equipment(tmp_path, monkeypatch):
    ui = CardStripUI()
    result, model = run_fixture(tmp_path, monkeypatch, ui, max_draws=3, max_steps=40)
    assert result["status"] == "stopped" and result["workflow"]["coverage_complete"] is False
    assert ui.inputs == [
        "home", "pool", "confirm", "return_result", "select_3", "select_2",
        "pool", "confirm", "return_result", "equipment", "pool", "confirm", "return_result",
    ]
    assert not model.planner_phases
    assert result["workflow"]["visited_pool_categories"] == ["costume", "equipment"]
    assert result["autonomy"]["observed"] == {"free_gacha": 3}
    assert result["autonomy"]["spent"] == {"diamonds": 0, "draw_tickets": 0, "cash_minor": 0}


def test_local_strip_requires_proven_scroll_then_checks_new_slot(tmp_path, monkeypatch):
    ui = CardStripUI(scroll=True)
    result, model = run_fixture(tmp_path, monkeypatch, ui, max_steps=35)
    assert result["status"] == "stopped" and result["workflow"]["coverage_complete"] is False
    assert ui.inputs == ["home", "select_3", "select_2", "select_4", "swipe", "select_4", "equipment"]
    assert not model.reviews and not model.planner_phases
    assert result["workflow"]["card_strip_offsets"] == {"costume": 1}
    assert len(result["workflow"]["inspected_pools"]) == 6


def test_moved_gold_border_does_not_accept_stale_pool_title(tmp_path, monkeypatch):
    ui = CardStripUI(stale=True)
    result, model = run_fixture(tmp_path, monkeypatch, ui, max_steps=35)
    assert result["status"] == "stopped" and result["workflow"]["coverage_complete"] is False
    assert ui.inputs == ["home", "pool", "confirm", "return_result", "select_3"]
    assert result["workflow"]["ambiguous_pool_scopes"] == ["首场服装Pickup池"]
    assert result["autonomy"]["observed"] == {"free_gacha": 1}
