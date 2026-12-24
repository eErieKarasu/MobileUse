"""Exercise the registered batch workflow with a local screen and no model."""
import json
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw
import pytest
import yaml

from app_automation.config import load_game
from app_automation.apps.browndust2.autonomy import AutonomousRequest
from perception.observation import FrameInfo
from perception.screenshot import Screenshot
from perception.text import TextResult, TextSpan
from perception.types import Box
from core.settings import Limits, Settings
from tasks.runner import run_tasks


ROOT = Path(__file__).resolve().parents[1]


class BatchUI:
    fingerprint = "synthetic-batch-ocr"
    confirmation_shows_balance = False

    def __init__(self, counts=(2, 1), *, fault=None):
        self.category = 0
        self.remaining = list(counts)
        self.phase = "category"
        self.fault = fault
        self.inputs = []
        self.frames = {}
        self.text = {}
        self.balances = (0, 61627, 186)

    def set_deadline(self, deadline):
        pass

    def wait(self, seconds):
        pass

    def assert_foreground(self, package):
        assert package == "com.neowizgames.game.browndust2"

    def screenshot(self):
        hud = self.phase in {"category", "result"} or self.phase == "confirm" and self.confirmation_shows_balance
        key = (self.phase, self.category, tuple(self.remaining), self.balances, self.fault, hud)
        if key not in self.frames:
            image = Image.new("RGB", (1904, 3040), (22, 25, 25))
            draw = ImageDraw.Draw(image)
            spans = []

            def label(value, x, y, width):
                draw.rectangle((x, y, x + width - 1, y + 38), fill="white")
                spans.append(TextSpan(text=value, score=1.0,
                                      bounds=Box(left=x, top=y, right=x + width, bottom=y + 39)))

            if hud and self.fault != "missing_balance":
                label("付费", 1161, 216, 91)
                label(str(self.balances[0]), 1270, 216, 40)
            if hud and self.fault != "paid_only":
                label("免费", 1400, 216, 95)
                label(f"{self.balances[1]:,}", 1507, 216, 155)
                label(str(self.balances[2]), 1765, 216, 89)
                draw.rectangle((1695, 220, 1735, 264), fill=(180, 40, 40))

            if self.phase in {"category", "confirm"}:
                label(("服装抽抽乐", "装备抽抽乐")[self.category], 152, 205, 220)
            if self.phase in {"category", "result"}:
                draw.line([(111, 2845), (102, 2853), (94, 2863), (103, 2873), (110, 2883)],
                          fill="white", width=4)
            if self.phase == "category":
                x = (1520, 1700)[self.category]
                draw.rectangle((x, 2800, x + 157, 2859), fill=(28, 56, 180))
                label("抽抽乐记录", 1620, 114, 220)
                label("抽1次", 928, 2460, 100)
                label("服装", 1565, 2882, 70)
                label("装备", 1745, 2882, 70)
                if self.remaining[self.category]:
                    draw.rectangle((223, 2810, 600, 2924), fill=(28, 56, 180))
                    if self.fault != "unreadable_entry":
                        label("所有免费抽抽乐", 300, 2843, 289)
            elif self.phase == "confirm":
                label("确认抽抽乐", 810, 1310, 235)
                count = self.remaining[self.category]
                category = ("服装", "装备")[self.category]
                if self.fault == "wrong_category":
                    category = ("装备", "服装")[self.category]
                label(f"目前有{count}次免费{category}抽抽乐可以抽取。", 600, 1412, 682)
                label("是否全部进行?", 800, 1480, 280)
                shown = count + 1 if self.fault == "count_mismatch" else count
                label("抽卡券1" if self.fault == "paid" else f"免费{shown}次", 868, 1546, 168)
                if self.fault == "low_score_price":
                    spans.append(TextSpan(text="抽卡券1", score=.1, bounds=Box(left=600,top=1580,right=780,bottom=1610)))
                if self.fault == "background_noise":
                    spans.append(TextSpan(text="e",score=.28,bounds=Box(left=1418,top=1152,right=1435,bottom=1167)))
                    spans.append(TextSpan(text="2/100",score=1.0,bounds=Box(left=521,top=1831,right=713,bottom=1879)))
                label("取消", 709, 1700, 78)
                label("确认", 1110, 1700, 78)
            elif self.phase == "result":
                label("抽取结果", 750, 295, 230)
                label("1/1", 425, 2570, 90)
            stream = BytesIO()
            image.save(stream, format="PNG")
            self.frames[key] = (stream.getvalue(), spans)
        png, spans = self.frames[key]
        frame = Screenshot.from_png(png)
        self.text[frame.fingerprint] = spans
        return frame

    def recognize(self, screen, timeout):
        return TextResult(frame=FrameInfo.from_screen(screen), producer=self.fingerprint,
                          spans=self.text[screen.fingerprint], elapsed_ms=0)

    def tap(self, x, y):
        if self.phase == "category" and 223 <= x <= 600 and y > 2800:
            assert self.remaining[self.category]
            self.inputs.append(("open", self.category))
            self.phase = "confirm"
        elif self.phase == "category" and x > 1500 and y > 2750:
            self.category = 1 if x > 1695 else 0
            self.inputs.append(("switch", self.category))
        elif self.phase == "confirm" and 1020 < x < 1355 and 1580 < y < 1920:
            self.inputs.append(("commit", self.category))
            if self.fault == "unknown_receipt":
                self.phase = "unknown"
            elif self.fault == "interrupt_after_submit":
                self.remaining[self.category] = 0
                self.phase = "result"
                raise KeyboardInterrupt
            else:
                self.remaining[self.category] = 0
                if self.fault == "paid_decreased":
                    self.balances = (self.balances[0] - 1, *self.balances[1:])
                if self.fault == "other_balances_changed":
                    self.balances = (self.balances[0], self.balances[1] - 300, self.balances[2] - 1)
                self.phase = "result" if self.category == 1 else "category"
        elif self.phase == "result" and x < 150 and y > 2800:
            self.inputs.append(("return", self.category))
            self.phase = "category"
        else:
            pytest.fail(f"Unexpected input at {self.phase} ({x}, {y})")


def run(tmp_path, monkeypatch, ui, *, budget=10, launch=False, steps=40):
    monkeypatch.setattr("app_automation.apps.browndust2.gacha.RapidOcrTextBackend", lambda: ui)
    request = AutonomousRequest(goal="抽取所有免费卡池", allow_free_gacha=True, max_free_draws=budget)
    settings = Settings(limits=Limits(settle_seconds=0, max_steps=steps))
    result, = run_tasks(ui, None, None, settings, load_game(ROOT / "apps", "browndust2"), "browndust2",
                        tmp_path, project_root=ROOT, local_workflow=True, autonomous_request=request, launch=launch)
    assert result["api_calls"] == 0
    return result


class LifecycleUI(BatchUI):
    """Exercise the same visual observer from launcher through login notices."""
    def __init__(self, *, fault=None):
        super().__init__(fault=fault)
        self.phase = "desktop"

    def launch_app(self, package):
        self.assert_foreground(package)
        assert self.phase == "desktop"
        self.inputs.append(("launch", package))
        self.phase = "title"

    def screenshot(self):
        from test_browndust_startup import make_screen
        if self.phase in {"title", "loading", "world", "move", "casino", "bonus", "notice"}:
            screen, spans = make_screen(self.phase)
            self.text[screen.fingerprint] = spans
            return screen
        if self.phase == "home":
            image = Image.new("RGB", (1904, 3040), (25, 25, 25))
            draw = ImageDraw.Draw(image)
            spans = []
            for label, x, y, width in (("我的小屋", 40, 610, 146), ("好友", 250, 610, 80),
                                       ("抽抽乐", 114, 2332, 132), ("角色", 355, 2332, 90),
                                       ("背包", 575, 2332, 90), ("任务", 1220, 2332, 100),
                                       ("活动", 1676, 2333, 91), ("商店", 134, 2546, 90),
                                       ("返回战场", 1255, 2865, 196)):
                draw.rectangle((x, y, x+width-1, y+38), fill="white")
                spans.append(TextSpan(text=label, score=1.0, bounds=Box(left=x,top=y,right=x+width,bottom=y+39)))
            data=BytesIO(); image.save(data, format="PNG")
            screen=Screenshot.from_png(data.getvalue()); self.text[screen.fingerprint]=spans
            return screen
        return super().screenshot()

    def wait(self, seconds):
        if self.phase == "loading":
            self.phase = "world"

    def tap(self, x, y):
        stages = {"title": "loading", "world": "move", "move": "casino", "casino": "bonus",
                  "bonus": "notice", "notice": "home", "home": "category"}
        if self.phase in stages:
            self.inputs.append(("navigate", self.phase))
            self.phase = stages[self.phase]
            return
        return super().tap(x, y)


def test_launcher_to_both_free_categories_uses_local_graph_only(tmp_path, monkeypatch):
    ui = LifecycleUI()
    result = run(tmp_path, monkeypatch, ui, launch=True)
    assert result["status"] == "completed", result["reason"]
    assert [value for action, value in ui.inputs if action == "navigate"] == [
        "title", "world", "move", "casino", "bonus", "notice", "home"]
    assert result["autonomy"]["attempted"] == result["autonomy"]["observed"] == {"free_gacha": 3}
    assert result["workflow"]["balance_before"] == result["workflow"]["balance_after"]


def mailbox_screen(page, *, arrow=True):
    """Rebuild a synthetic mailbox from the checked-in layout and its anchors."""
    assets = ROOT / "apps/browndust2/resources/detectors/mail-ui"
    anchors = json.loads((assets / "provenance.json").read_text())["anchors"]
    definitions = yaml.safe_load((assets / "pages.yaml").read_text())["pages"]
    required = next(item["required"] for item in definitions if item["page"] == page)
    with Image.open(assets / (page + "_layout.png")) as layout:
        image = layout.resize((1904, 3040))
    for anchor in required:
        with Image.open(assets / (anchor + ".png")) as patch:
            image.paste(patch, tuple(anchors[anchor][1][:2]))
    draw = ImageDraw.Draw(image)
    draw.rectangle((58, 2826, 153, 2899), fill="black")
    if arrow:
        draw.line([(111, 2845), (102, 2853), (94, 2863), (103, 2873), (110, 2883)], fill="white", width=5)
    stream = BytesIO()
    image.save(stream, format="PNG")
    return Screenshot.from_png(stream.getvalue())


def test_batch_from_completed_mailbox_returns_once_then_draws(tmp_path, monkeypatch):
    class MailboxUI(LifecycleUI):
        def __init__(self):
            super().__init__()
            self.phase = "mail_empty"
            self.mailbox = mailbox_screen(self.phase)

        def screenshot(self):
            if self.phase == "mail_empty":
                screen = Screenshot.from_png(self.mailbox.png)
                self.text[screen.fingerprint] = []
                return screen
            return super().screenshot()

        def tap(self, x, y):
            if self.phase == "mail_empty":
                assert 58 <= x < 153 and 2826 <= y < 2899
                self.inputs.append(("navigate", "mail_back"))
                self.phase = "home"
            else:
                super().tap(x, y)

    ui = MailboxUI()
    monkeypatch.setattr("app_automation.apps.browndust2.gacha.RapidOcrTextBackend", lambda: ui)
    request = AutonomousRequest(goal="抽取所有免费卡池", allow_free_gacha=True, max_free_draws=3)
    mail, draw = run_tasks(ui, None, None, Settings(limits=Limits(settle_seconds=0)),
                           load_game(ROOT / "apps", "browndust2"), "browndust2", tmp_path,
                           task_id="邮箱物品领取", then_request=request)
    assert mail["status"] == draw["status"] == "completed"
    assert mail["workflow"]["completion_outcome"] == "already_empty"
    assert draw["autonomy"]["observed"] == {"free_gacha": 3}
    assert [target for action, target in ui.inputs if action == "navigate"] == ["mail_back", "home"]


@pytest.mark.parametrize(("page", "arrow"), [("mail_available", True), ("mail_empty", False)])
def test_batch_cannot_leave_mail_without_empty_page_and_return_arrow(page, arrow):
    from app_automation.apps.browndust2.gacha_batch import BatchGachaObserver
    ui = BatchUI()
    screen = mailbox_screen(page, arrow=arrow)
    ui.text[screen.fingerprint] = []
    observation = BatchGachaObserver(ui, mail_return=True).observe(screen)
    assert observation.classified_scene == "unknown"
    assert all(element.key != "mail_back" for element in observation.elements)


def test_mail_navigation_is_not_replayed_or_used_for_pending_draw_receipts():
    from app_automation.apps.browndust2.gacha_batch import BatchFreeDrawWorkflow, BatchGachaObserver
    from app_automation.apps.browndust2.gacha_recovery import RecoveryNavigator
    ui = BatchUI()
    frame = mailbox_screen("mail_empty")
    ui.text[frame.fingerprint] = []
    observer = BatchGachaObserver(ui, mail_return=True)
    observation = observer.observe(frame)
    flow = BatchFreeDrawWorkflow(observer, set())
    first = flow.propose_local(observation)
    assert first.move.action == "tap" and flow.node.id == "return_from_mail"
    flow.action_executed(first)
    for _ in range(flow.pending.node.max_waits):
        assert flow.propose_local(observation).move.action == "wait"
    assert flow.propose_local(observation).move.action == "stop"
    assert RecoveryNavigator(observer, "costume").step(observation).move.action == "stop"


def test_preorder_overlay_is_closed_by_back_before_free_draws(tmp_path, monkeypatch):
    class PreorderUI(LifecycleUI):
        def screenshot(self):
            if self.phase == "preorder":
                from test_browndust_startup import make_screen
                screen, spans = make_screen("preorder")
                self.text[screen.fingerprint] = spans
                return screen
            return super().screenshot()
        def tap(self, x, y):
            if self.phase == "preorder":
                pytest.fail("A preorder poster must never receive a tap")
            notice = self.phase == "notice"
            super().tap(x, y)
            if notice:
                self.phase = "preorder"
        def back(self):
            assert self.phase == "preorder"
            self.inputs.append(("navigate", "preorder_back"))
            self.phase = "home"
    ui = PreorderUI()
    result = run(tmp_path, monkeypatch, ui, launch=True)
    assert result["status"] == "completed", result["reason"]
    assert ("navigate", "preorder_back") in ui.inputs


@pytest.mark.parametrize("fault", [None, "missing_balance"])
def test_calibrated_orientation_is_prepared_and_restored_on_every_exit(tmp_path, monkeypatch, fault):
    from contextlib import contextmanager
    from runtime.checkpoint import CheckpointError, DurableState
    class RotatingUI(BatchUI):
        rotations = []
        @contextmanager
        def display_rotation(self, rotation):
            self.rotations.append(("prepare", rotation))
            try:
                yield {"previous": "sensor"}
            finally:
                state_path, = (tmp_path / ".state/browndust2").glob("*-free-batch.json")
                with pytest.raises(CheckpointError, match="locked"):
                    with DurableState(state_path):
                        pass
                self.rotations.append(("restore", "sensor"))
    ui = RotatingUI(fault=fault)
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == ("completed" if fault is None else "stopped")
    assert ui.rotations == [("prepare", "portrait"), ("restore", "sensor")]


def test_new_pending_receipt_keeps_its_landscape_screen(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from test_observation import frame

    landscape = frame(size=(3040, 1904))

    class ReceiptUI(BatchUI):
        def display_rotation(self, rotation):
            return nullcontext({"rotation": 0})

        def reapply_display_rotation(self, rotation):
            pytest.fail("A pending draw receipt must retain its viewport")

        def screenshot(self):
            if self.phase == "unknown":
                self.text[landscape.fingerprint] = []
                return landscape
            return super().screenshot()

    ui = ReceiptUI(fault="unknown_receipt")
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "stopped" and result["workflow"]["pending_submission"]
    assert [action for action in ui.inputs if action[0] == "commit"] == [("commit", 0)]


@pytest.mark.parametrize("phase", ["prepare", "restore", "unknown_restore"])
def test_rotation_failure_reason_survives_the_task_log(tmp_path, monkeypatch, phase):
    from contextlib import contextmanager
    import json
    from mobile.adb import DeviceError
    from mobile.display import DisplayRotationError

    detail = f"phase={phase} key=user_rotation before=1 requested=0 observed=[1, 1, 1]"

    class RotationFailureUI(BatchUI):
        @contextmanager
        def display_rotation(self, rotation):
            if phase == "prepare":
                raise DisplayRotationError(detail)
            yield {"rotation": rotation}
            if phase == "unknown_restore":
                raise RuntimeError("untrusted transport output")
            raise DisplayRotationError(detail)

        def screenshot(self):
            assert phase != "prepare"
            raise DeviceError("Test screenshot unavailable")

    result = run(tmp_path, monkeypatch, RotationFailureUI())
    assert result["status"] == "stopped" and result["executed_actions"] == 0
    raw = (Path(result["log_dir"]) / "actions.jsonl").read_text()
    events = [json.loads(line) for line in raw.splitlines()]
    assert "untrusted transport output" not in raw
    assert events[-1]["reason"] == result["reason"]
    if phase == "prepare":
        assert result["reason"] == detail
    else:
        restore, = (event for event in events if event["event"] == "display_rotation_restore_failed")
        assert restore["reason"] == (detail if phase == "restore" else "Display rotation restore failed: RuntimeError")
        assert restore["reason"] in result["reason"] and "Test screenshot unavailable" in result["reason"]


def test_batch_submits_once_per_category_and_verifies_disappearance(tmp_path, monkeypatch):
    ui = BatchUI()
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed"
    assert ui.inputs == [("open", 0), ("commit", 0), ("switch", 1), ("open", 1), ("commit", 1), ("return", 1)]
    assert result["workflow"]["coverage_complete"]
    ledger = result["autonomy"]
    assert ledger["attempted"] == ledger["observed"] == {"free_gacha": 3}
    assert ledger["spent"] == {"diamonds": 0, "draw_tickets": 0, "cash_minor": 0}
    receipts = [item for item in ledger["journal"] if item["operation"] == "free_gacha"]
    assert all(item["effect_observations"][-1]["basis"] == "local_workflow_receipt" for item in receipts)


def test_empty_categories_are_skipped_and_budget_is_enforced(tmp_path, monkeypatch):
    ui = BatchUI((0, 2))
    result = run(tmp_path, monkeypatch, ui, budget=1)
    assert result["status"] == "stopped" and not result["autonomy"]["attempted"]
    assert ui.inputs == [("switch", 1), ("open", 1)]


@pytest.mark.parametrize(("fault", "inputs"), [("paid", [("open", 0)]), ("unreadable_entry", []),
    ("wrong_category", [("open", 0)]), ("count_mismatch", [("open", 0)]), ("low_score_price", [("open", 0)])])
def test_ambiguous_entry_or_paid_confirmation_never_submits(tmp_path, monkeypatch, fault, inputs):
    ui = BatchUI(fault=fault)
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "stopped" and not result["autonomy"]["attempted"]
    assert ui.inputs == inputs


def test_low_score_latin_background_noise_above_dialog_is_not_a_price(tmp_path, monkeypatch):
    ui = BatchUI(fault="background_noise")
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed"


def test_pending_batch_survives_a_restart_without_resubmission(tmp_path, monkeypatch):
    ui = BatchUI(fault="unknown_receipt")
    first = run(tmp_path, monkeypatch, ui)
    assert first["autonomy"]["pending_action"]["operation"] == "free_gacha"
    assert not first["autonomy"]["observed"]
    resumed = BatchUI()
    second = run(tmp_path, monkeypatch, resumed)
    assert second["status"] == "stopped" and not resumed.inputs


def test_interrupted_transport_recovers_visible_result_without_repeating_draw(tmp_path, monkeypatch):
    ui = BatchUI(fault="interrupt_after_submit")
    first = run(tmp_path, monkeypatch, ui)
    assert first["status"] == "interrupted"
    assert first["autonomy"]["pending_action"]["dispatch_status"] == "unknown"
    ui.fault = None
    second = run(tmp_path, monkeypatch, ui, launch=True)
    assert second["status"] == "completed", second["reason"]
    assert ui.inputs.count(("commit", 0)) == ui.inputs.count(("commit", 1)) == 1
    receipt = second["workflow"]["submissions"]["costume"]["receipt"]
    assert receipt["basis"] == "local_workflow_recovered_receipt"
    original = next(item for item in second["autonomy"]["journal"] if item["operation"] == "free_gacha")
    assert original["dispatch_status"] == "unknown"  # Transport history is immutable.
    assert not second["workflow"]["pending_submission"]


def test_interrupted_submission_recovers_from_title_without_relaunch(tmp_path, monkeypatch):
    ui = BatchUI(fault="interrupt_after_submit")
    first = run(tmp_path, monkeypatch, ui)
    assert first["status"] == "interrupted"
    resumed = LifecycleUI()
    resumed.phase = "title"
    resumed.remaining[0] = 0  # The original transport actually drew costume.
    second = run(tmp_path, monkeypatch, resumed, launch=True, steps=70)
    assert second["status"] == "completed", second["reason"]
    assert not any(action == "launch" for action, _ in resumed.inputs)
    assert ("commit", 0) not in resumed.inputs and resumed.inputs.count(("commit", 1)) == 1
    records = second["autonomy"]["journal"]
    original = next(item for item in records if item["operation"] == "free_gacha")
    assert original["dispatch_status"] == "unknown" and original["outcome"] == "observed"
    assert second["workflow"]["recovery_navigation"]


def test_lost_free_entry_navigation_has_bounded_retry_without_duplicate_commit(tmp_path, monkeypatch):
    class LostOpen(BatchUI):
        lost = False
        def tap(self, x, y):
            if self.phase == "category" and x < 620 and y > 2800 and not self.lost:
                self.lost = True
                self.inputs.append(("lost_open", self.category))
                return
            return super().tap(x, y)
    ui = LostOpen()
    result = run(tmp_path, monkeypatch, ui, steps=50)
    assert result["status"] == "completed", result["reason"]
    assert ui.inputs.count(("lost_open", 0)) == 1
    assert ui.inputs.count(("commit", 0)) == ui.inputs.count(("commit", 1)) == 1


def test_unknown_startup_keeps_navigation_effect_unverified():
    from app_automation.apps.browndust2.gacha_batch import BatchFreeDrawWorkflow, BatchGachaObserver
    ui = LifecycleUI()
    ui.phase = "title"
    observer = BatchGachaObserver(ui)
    flow = BatchFreeDrawWorkflow(observer, {"抽取所有免费卡池"})
    decision = flow.propose_local(observer.observe(ui.screenshot()))
    flow.action_executed(decision)
    ui.phase = "unknown"
    decision = flow.propose_local(observer.observe(ui.screenshot()))
    assert decision.move.action == "wait" and flow.pending.node.id == "startup_enter"
    assert flow.last_effect.status == "no_effect"
    assert flow.pending.waits == 1


def test_home_to_draw_waits_for_loading_before_accepting_the_category():
    from app_automation.apps.browndust2.gacha_batch import BatchFreeDrawWorkflow, BatchGachaObserver
    ui = LifecycleUI()
    flow = BatchFreeDrawWorkflow(BatchGachaObserver(ui), set())
    ui.phase = "home"
    decision = flow.propose_local(flow.observer.observe(ui.screenshot()))
    assert decision.move.action == "tap" and flow.node.id == "open_gacha"
    flow.action_executed(decision)
    ui.phase = "loading"
    assert flow.propose_local(flow.observer.observe(ui.screenshot())).move.action == "wait"
    assert flow.pending.node.id == "open_gacha" and flow.last_effect.status == "no_effect"
    ui.phase = "category"
    assert flow.propose_local(flow.observer.observe(ui.screenshot())).move.action == "tap"
    assert flow.pending is None and flow.node.id == "open_batch"


def test_no_free_opportunities_is_already_done_with_balance_and_two_category_evidence(tmp_path, monkeypatch):
    ui = BatchUI((0, 0))
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed"
    assert result["autonomy"]["completion_outcome"] == "already_done"
    assert ui.inputs == [("switch", 1)]
    assert result["workflow"]["balance_before"] == result["workflow"]["balance_after"]
    assert set(result["workflow"]["cleared_categories"]) == {"costume", "equipment"}


def test_terminal_header_container_survives_ocr_glyph_box_jitter(tmp_path, monkeypatch):
    class JitterHeader(BatchUI):
        jitter_calls = 0
        def recognize(self, screen, timeout):
            result = super().recognize(screen, timeout)
            self.jitter_calls += 1
            offset = 7 if self.jitter_calls % 2 else 0
            spans = []
            for span in result.spans:
                if span.text in {"服装抽抽乐", "装备抽抽乐"}:
                    bounds = span.bounds.model_copy(update={"left": span.bounds.left+offset, "right": span.bounds.right+offset})
                    span = span.model_copy(update={"bounds": bounds, "text": " " + span.text if offset else span.text})
                spans.append(span)
            return result.model_copy(update={"spans": spans})
    ui = JitterHeader((0, 0))
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    marker = next(item for item in result["workflow"]["observation"]["elements"] if item["key"] == "batch_category")
    assert marker["bounds"] == {"left": 120, "top": 170, "right": 500, "bottom": 295}


@pytest.mark.parametrize("fault", ["paid_decreased", "missing_balance"])
def test_missing_or_changed_paid_balance_prevents_completion(tmp_path, monkeypatch, fault):
    ui = BatchUI(fault=fault)
    ui.balances = (7, 61627, 186)
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "stopped"
    assert not result["workflow"]["coverage_complete"]
    if fault == "missing_balance":
        assert ui.inputs == [("open", 0)] and not result["autonomy"]["attempted"]
    else:
        assert ui.inputs == [("open", 0), ("commit", 0)]
        assert result["autonomy"]["pending_action"]["operation"] == "free_gacha"


@pytest.mark.parametrize("fault", ["paid_only", "other_balances_changed"])
def test_free_diamond_and_ticket_balances_do_not_gate_batch_receipts(tmp_path, monkeypatch, fault):
    ui = BatchUI(fault=fault)
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    workflow, ledger = result["workflow"], result["autonomy"]
    assert workflow["balance_before"] == workflow["balance_after"] == {"paid": "0"}
    assert all(workflow["submissions"][key]["receipt"] for key in ("costume", "equipment"))
    assert ledger["attempted"] == ledger["observed"] == {"free_gacha": 3}
    assert ledger["spent"] == {"diamonds": 0, "draw_tickets": 0, "cash_minor": 0}


@pytest.mark.parametrize("loads_balance", [True, False])
def test_category_switch_allows_the_hud_to_load_before_opening_the_footer(tmp_path, monkeypatch, loads_balance):
    class LoadingHud(BatchUI):
        missing_frames = 0
        def screenshot(self):
            original = self.fault
            if self.phase == "category" and self.category == 1 and (not loads_balance or self.missing_frames < 2):
                self.missing_frames += 1
                self.fault = "missing_balance"
                value = super().screenshot()
                self.fault = original
                return value
            return super().screenshot()
    ui = LoadingHud()
    result = run(tmp_path, monkeypatch, ui)
    if loads_balance:
        assert result["status"] == "completed", result["reason"]
        assert ui.missing_frames == 2
        assert ui.inputs.count(("commit", 0)) == ui.inputs.count(("commit", 1)) == 1
    else:
        assert result["status"] == "stopped"
        assert ui.inputs == [("open", 0), ("commit", 0), ("switch", 1), ("open", 1)]
        assert set(result["workflow"]["submissions"]) == {"costume"}


@pytest.mark.parametrize("dialog", ["free", "no_balance", "balance_disappears", "balance_changes", "paid_on_recheck",
                                    "wrong_category"])
def test_step_up_opens_free_footer_and_checks_the_confirmation_before_spending(tmp_path, monkeypatch, dialog):
    from test_browndust_step_up_entry import FREE_BUTTON, empty_step_up_frame, step_up_frame

    pages = {"step_up": step_up_frame(), "step_up_empty": empty_step_up_frame()}

    class StepUpUI(BatchUI):
        confirm_frames = 0

        def screenshot(self):
            if self.phase in pages:
                recorded, spans = pages[self.phase]
                screen = Screenshot.from_png(recorded.png)
                self.text[screen.fingerprint] = spans
                return screen
            if self.phase == "confirm" and self.category == 0:
                self.confirm_frames += 1
                self.confirmation_shows_balance = dialog != "no_balance"
                if self.confirm_frames > 1:
                    if dialog == "balance_disappears":
                        self.confirmation_shows_balance = False
                    elif dialog == "balance_changes":
                        self.balances = (1, 61627, 186)
                    elif dialog == "paid_on_recheck":
                        self.fault = "paid"
            return super().screenshot()

        def tap(self, x, y):
            if self.phase == "step_up":
                assert (x, y) == FREE_BUTTON.center
                self.inputs.append(("open", self.category))
                self.phase = "confirm"
            elif self.phase == "step_up_empty":
                assert 1695 < x < 1880 and 2750 < y < 2960
                self.inputs.append(("switch", 1))
                self.phase, self.category = "category", 1
            else:
                previous = self.phase
                super().tap(x, y)
                if self.category == 0 and self.phase == "category":
                    self.phase = "result" if previous == "confirm" else "step_up_empty"

    ui = StepUpUI(fault="wrong_category" if dialog == "wrong_category" else None)
    ui.phase = "step_up"
    result = run(tmp_path, monkeypatch, ui)
    if dialog == "free":
        assert result["status"] == "completed", result["reason"]
        assert ui.inputs == [("open", 0), ("commit", 0), ("return", 0), ("switch", 1),
                             ("open", 1), ("commit", 1), ("return", 1)]
        balance = {"paid": "0"}
        assert result["workflow"]["balance_before"] == result["workflow"]["balance_after"] == balance
        assert all(s["receipt"] for s in result["workflow"]["submissions"].values())
        assert result["autonomy"]["attempted"] == result["autonomy"]["observed"] == {"free_gacha": 3}
    else:
        assert result["status"] == "stopped"
        assert ui.inputs == [("open", 0)]
        assert not result["autonomy"]["attempted"] and not result["workflow"]["submissions"]


def test_opening_costume_cannot_claim_an_equipment_confirmation():
    from app_automation.apps.browndust2.gacha_batch import BatchFreeDrawWorkflow, BatchGachaObserver

    ui = BatchUI()
    flow = BatchFreeDrawWorkflow(BatchGachaObserver(ui), set())
    opening = flow.propose_local(flow.observer.observe(ui.screenshot()))
    flow.action_executed(opening)
    ui.phase, ui.category = "confirm", 1
    decision = flow.propose_local(flow.observer.observe(ui.screenshot()))
    assert decision.move.action == "stop"
    assert flow.last_effect.status == "unexpected"


def test_portrait_summary_uses_paid_balance_and_optional_card_frames():
    from app_automation.apps.browndust2.gacha_batch import BatchGachaObserver, BATCH_RESULT
    from app_automation.apps.browndust2.gacha_batch_result import result_cards
    image = Image.new("RGB", (1904, 3040), (235, 235, 235))
    template = Image.open(ROOT / "apps/browndust2/resources/gacha/batch-card-lattice.png")
    assert not result_cards(image)  # loading white screen has no result frames
    image.paste(template, (744, 1496))
    image.paste(template, (972, 1496))
    assert len(result_cards(image)) == 2
    draw = ImageDraw.Draw(image)
    draw.rectangle((58, 2826, 152, 2898), fill=(100, 100, 100))
    draw.line([(111, 2845), (102, 2853), (94, 2863), (103, 2873), (110, 2883)], fill="white", width=4)
    spans = [TextSpan(text=text,score=1.0,bounds=Box(left=x,top=y,right=x+w,bottom=y+50))
             for text,x,y,w in (("付费",1161,216,91),("0",1270,216,40),("4/100",906,2258,190))]
    class Text:
        fingerprint = "summary-template-test"
        def recognize(self, screen, timeout):
            return TextResult(frame=FrameInfo.from_screen(screen),producer=self.fingerprint,spans=spans,elapsed_ms=0)
    def observe():
        output=BytesIO();image.save(output,format="PNG")
        return BatchGachaObserver(Text()).observe(Screenshot.from_png(output.getvalue()))
    assert observe().element("batch_result_back").attributes["count"] == "2"
    for x in (744, 972):
        draw.rectangle((x, 1496, x + template.width - 1, 1496 + template.height - 1), fill=(235, 235, 235))
    assert observe().element("batch_result_back").attributes["count"] == "0"
    spans[-1] = spans[-1].model_copy(update={"text": "13/1000"})
    assert observe().element("batch_result_back").attributes["progress"] == "13"
    assert observe().element("batch_result_back").attributes["progress_total"] == "1000"
    spans[-1] = spans[-1].model_copy(update={"text": "101/100"})
    assert observe().classified_scene != BATCH_RESULT
    spans.clear()
    assert observe().classified_scene != BATCH_RESULT  # white return page alone is insufficient


def test_recorded_batch_entry_rechecks_preserve_paid_balance():
    from app_automation.apps.browndust2.gacha_batch import BatchFreeDrawWorkflow, BatchGachaObserver
    from perception.rapid_text import RapidOcrTextBackend
    directory = ROOT / "logs/2026-11-13/browndust2/164918_autonomous_request_555c7560"
    if not directory.exists():
        pytest.skip("Local recorded verification pairs are not present")
    observer = BatchGachaObserver(RapidOcrTextBackend())
    for step in (14, 15, 16, 17):
        initial = observer.observe(Screenshot.from_png((directory / f"step_{step:03d}.png").read_bytes()))
        verified = observer.observe(Screenshot.from_png((directory / f"step_{step:03d}_verified.png").read_bytes()))
        flow = BatchFreeDrawWorkflow(observer, {"抽取所有免费卡池"})
        decision = flow.propose_local(initial)
        assert flow.node.id == "open_batch"
        flow.validate_candidate(verified, decision)
        assert flow._balance(verified) == flow.balance_before == {"paid": "0"}


def test_recorded_equipment_result_with_thousand_point_counter():
    from app_automation.apps.browndust2.gacha_batch import BatchGachaObserver, BATCH_RESULT
    from perception.rapid_text import RapidOcrTextBackend
    path = ROOT / "logs/2026-11-13/browndust2/170609_autonomous_request_264b7f04/step_030.png"
    if not path.exists():
        pytest.skip("Local recorded equipment result is not present")
    observation = BatchGachaObserver(RapidOcrTextBackend()).observe(Screenshot.from_png(path.read_bytes()))
    assert observation.classified_scene == BATCH_RESULT
    assert observation.element("batch_result_back").attributes["progress_total"] == "1000"
    assert observation.element("batch_balance").attributes == {"paid": "0"}


def test_recorded_finish_rechecks_use_the_loaded_header_container():
    from app_automation.apps.browndust2.gacha_batch import BatchFreeDrawWorkflow, BatchGachaObserver
    from perception.rapid_text import RapidOcrTextBackend
    directory = ROOT / "logs/2026-11-13/browndust2/171028_autonomous_request_9fd3da38"
    if not directory.exists():
        pytest.skip("Local recorded terminal verification pairs are not present")
    observer = BatchGachaObserver(RapidOcrTextBackend())
    for step in (9, 10, 11):
        initial = observer.observe(Screenshot.from_png((directory / f"step_{step:03d}.png").read_bytes()))
        verified = observer.observe(Screenshot.from_png((directory / f"step_{step:03d}_verified.png").read_bytes()))
        flow = BatchFreeDrawWorkflow(observer, {"抽取所有免费卡池"})
        flow.cleared = {"costume": "earlier-costume", "equipment": "earlier-equipment"}
        flow.balance_before = {"paid": "0"}
        decision = flow.propose_local(initial)
        assert decision.move.action == "finish"
        flow.validate_candidate(verified, decision)


@pytest.mark.parametrize(("first", "second", "shift_y"), [
    # Edges of the OCR word polygon's bounding box in the four recorded rechecks.
    ((112, 2330, 246, 2386), (114, 2330, 246, 2386), 0),
    ((112, 2332, 246, 2386), (114, 2332, 246, 2386), 0),
    ((114, 2330, 246, 2386), (112, 2330, 246, 2386), 0),
    ((114, 2330, 246, 2386), (114, 2332, 246, 2386), 0),
    # The same label and control genuinely move while still in the home anchor region.
    ((114, 2330, 246, 2386), (114, 2352, 246, 2408), 22),
])
def test_batch_home_recheck_distinguishes_ocr_jitter_from_movement(first, second, shift_y):
    from app_automation.apps.browndust2.gacha_batch import BatchFreeDrawWorkflow, BatchGachaObserver
    from tasks.workflow import WorkflowViolation

    ui = LifecycleUI()
    ui.phase = "home"
    initial_screen = ui.screenshot()
    spans = ui.text[initial_screen.fingerprint]
    observer = BatchGachaObserver(ui)
    flow = BatchFreeDrawWorkflow(observer, {"抽取所有免费卡池"})

    def observe(screen, edges):
        left, top, right, bottom = edges
        bounds = Box(left=left, top=top, right=right, bottom=bottom)
        ui.text[screen.fingerprint] = [
            span.model_copy(update={"bounds": bounds}) if span.text == "抽抽乐" else span for span in spans
        ]
        return observer.observe(screen)

    initial = observe(initial_screen, first)
    decision = flow.propose_local(initial)
    assert flow.node.id == "open_gacha"

    image = initial_screen.image()
    image.putpixel((0, 0), (24, 24, 24))  # A fresh frame with the same home controls.
    if shift_y:
        region = (100, 2220, 255, 2388)
        control = image.crop(region)
        image.paste((25, 25, 25), region)
        image.paste(control, (region[0], region[1] + shift_y))
    png = BytesIO()
    image.save(png, format="PNG")
    current = observe(Screenshot.from_png(png.getvalue()), second)
    assert current.classified_scene == initial.classified_scene
    assert current.element("open_gacha").text == initial.element("open_gacha").text
    if shift_y:
        with pytest.raises(WorkflowViolation):
            flow.validate_candidate(current, decision)
    else:
        flow.validate_candidate(current, decision)
