"""Exercise the registered batch workflow with a local screen and no model."""
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw
import pytest

from games.base import load_game
from games.browndust2.autonomy import AutonomousRequest
from perception.observation import FrameInfo
from perception.screenshot import Screenshot
from perception.text import TextResult, TextSpan
from perception.types import Box
from settings import Limits, Settings
from tasks.runner import run_tasks


ROOT = Path(__file__).resolve().parents[1]


class BatchUI:
    fingerprint = "synthetic-batch-ocr"

    def __init__(self, counts=(2, 1), *, fault=None):
        self.category = 0
        self.remaining = list(counts)
        self.phase = "category"
        self.fault = fault
        self.inputs = []
        self.frames = {}
        self.text = {}

    def set_deadline(self, deadline):
        pass

    def wait(self, seconds):
        pass

    def assert_foreground(self, package):
        assert package == "com.neowizgames.game.browndust2"

    def screenshot(self):
        key = (self.phase, self.category, tuple(self.remaining))
        if key not in self.frames:
            image = Image.new("RGB", (1904, 3040), (22, 25, 25))
            draw = ImageDraw.Draw(image)
            spans = []

            def label(value, x, y, width):
                draw.rectangle((x, y, x + width - 1, y + 38), fill="white")
                spans.append(TextSpan(text=value, score=1.0,
                                      bounds=Box(left=x, top=y, right=x + width, bottom=y + 39)))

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
            else:
                self.remaining[self.category] = 0
                self.phase = "result" if self.category == 1 else "category"
        elif self.phase == "result" and x < 150 and y > 2800:
            self.inputs.append(("return", self.category))
            self.phase = "category"
        else:
            pytest.fail(f"Unexpected input at {self.phase} ({x}, {y})")


def run(tmp_path, monkeypatch, ui, *, budget=10):
    monkeypatch.setattr("games.browndust2.gacha.RapidOcrTextBackend", lambda: ui)
    request = AutonomousRequest(goal="抽取所有免费卡池", allow_free_gacha=True, max_free_draws=budget)
    settings = Settings(limits=Limits(settle_seconds=0, max_steps=28))
    result, = run_tasks(ui, None, None, settings, load_game(ROOT / "games", "browndust2"), "browndust2",
                        tmp_path, project_root=ROOT, local_workflow=True, autonomous_request=request)
    assert result["api_calls"] == 0
    return result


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


def test_portrait_summary_requires_distinct_card_frames_and_hud():
    from games.browndust2.gacha_batch import BatchGachaObserver, BATCH_RESULT
    from games.browndust2.gacha_batch_result import result_cards
    image = Image.new("RGB", (1904, 3040), (235, 235, 235))
    template = Image.open(ROOT / "games/browndust2/resources/gacha/batch-card-lattice.png")
    assert not result_cards(image)  # loading white screen has no result frames
    image.paste(template, (744, 1496))
    image.paste(template, (972, 1496))
    assert len(result_cards(image)) == 2
    draw = ImageDraw.Draw(image)
    draw.rectangle((58, 2826, 152, 2898), fill=(100, 100, 100))
    draw.line([(111, 2845), (102, 2853), (94, 2863), (103, 2873), (110, 2883)], fill="white", width=4)
    spans = [TextSpan(text=text,score=1.0,bounds=Box(left=x,top=y,right=x+w,bottom=y+50))
             for text,x,y,w in (("付费",1161,216,91),("免费",1400,216,95),
                               ("61,627",1507,214,155),("186",1765,216,89),("4/100",906,2258,190))]
    class Text:
        fingerprint = "summary-template-test"
        def recognize(self, screen, timeout):
            return TextResult(frame=FrameInfo.from_screen(screen),producer=self.fingerprint,spans=spans,elapsed_ms=0)
    def observe():
        output=BytesIO();image.save(output,format="PNG")
        return BatchGachaObserver(Text()).observe(Screenshot.from_png(output.getvalue()))
    assert observe().element("batch_result_back").attributes["count"] == "2"
    spans.clear()
    assert observe().classified_scene != BATCH_RESULT  # white return page alone is insufficient
