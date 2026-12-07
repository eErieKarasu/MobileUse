"""Drive batch submission, animation navigation, and receipt review through run_tasks."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image
import pytest

from perception.screenshot import Screenshot
from test_browndust_batch_gacha import BatchUI, run


@lru_cache
def animation_png(controls):
    background = (0, 0, 0) if controls == "black" else (32, 35, 40)
    image = Image.new("RGB", (1904, 3040), background)
    fixture = Path(__file__).parent / "fixtures/browndust2-animation/controls.png"
    if controls not in {"absent", "black"}:
        with Image.open(fixture) as buttons:
            image.paste(buttons, (1440, 325))
    if controls == "obscured":
        # The adjacent control remains visible but the fast-forward icon is covered.
        image.paste((32, 35, 40), (1720, 350, 1840, 466))
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class AnimationUI(BatchUI):
    def __init__(self, counts=(2, 0), *, controls="visible", after_skip="result"):
        super().__init__(counts)
        self.controls = controls
        self.after_skip = after_skip
        self.animation_frames = 0
        self.remaining_frames = None
        self.interrupt_skip = False
        self.result_frames = {}

    def screenshot(self):
        if self.phase == "animation":
            if self.remaining_frames == 0:
                self.phase = self.after_skip
            else:
                self.animation_frames += 1
                if self.remaining_frames is not None:
                    self.remaining_frames -= 1
                screen = Screenshot.from_png(animation_png(self.controls))
                self.text[screen.fingerprint] = []
                return screen
        screen = super().screenshot()
        if self.phase == "result":
            self.result_frames[self.category] = screen.fingerprint
        return screen

    def tap(self, x, y):
        if self.phase == "animation":
            assert self.controls == "visible"
            assert 1742 <= x < 1819 and 381 <= y < 436
            assert self.animation_frames >= 2  # initial observation and dispatch recheck
            self.inputs.append(("skip", self.category))
            # Even after the tap returns, two identical animation frames precede the result.
            self.remaining_frames = 2
            if self.interrupt_skip:
                raise KeyboardInterrupt
            return
        was_confirmation = self.phase == "confirm"
        super().tap(x, y)
        if was_confirmation:
            self.phase = "animation"
            self.animation_frames = 0
            self.remaining_frames = None if self.controls == "visible" else 3


def test_one_fast_forward_per_submission_then_receipt_from_result_frame(tmp_path, monkeypatch):
    ui = AnimationUI((2, 1))
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    assert ui.inputs == [
        ("open", 0), ("commit", 0), ("skip", 0), ("return", 0), ("switch", 1),
        ("open", 1), ("commit", 1), ("skip", 1), ("return", 1),
    ]
    for index, category in enumerate(("costume", "equipment")):
        submission = result["workflow"]["submissions"][category]
        receipt = submission["receipt"]
        assert receipt["frame_fingerprint"] == ui.result_frames[index]
        assert receipt["assessment"]["action_id"] == submission["action_id"]
    assert result["autonomy"]["attempted"] == result["autonomy"]["observed"] == {"free_gacha": 3}


@pytest.mark.parametrize(("intervals", "expected_taps"), [
    (["black", "black"], 2),  # The third presentation exceeds this two-draw batch.
    (["obscured"], 1),  # A missed icon on one noisy frame is still the same presentation.
])
def test_only_distinct_presentations_can_be_skipped_within_draw_count(tmp_path, monkeypatch, intervals, expected_taps):
    class MultipleClips(AnimationUI):
        def __init__(self):
            super().__init__((2, 0))
            self.intervals = list(intervals)

        def screenshot(self):
            if self.phase == "animation" and self.remaining_frames == 0 and self.intervals:
                screen = Screenshot.from_png(animation_png(self.intervals.pop(0)))
                self.text[screen.fingerprint] = []
                # After the final interval the clip can finish naturally even if no tap is sent.
                self.remaining_frames = None if self.intervals else 4
                return screen
            return super().screenshot()

    ui = MultipleClips()
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    assert ui.inputs == [("open", 0), ("commit", 0)] + [("skip", 0)] * expected_taps + [
        ("return", 0), ("switch", 1),
    ]
    assert not ui.intervals
    assert result["workflow"]["submissions"]["costume"]["receipt"]["frame_fingerprint"] == ui.result_frames[0]


def test_continuously_visible_button_only_skips_forward_card_progress(tmp_path, monkeypatch):
    @lru_cache(maxsize=3)
    def card_png(card):
        fixture = Path(__file__).parent / f"fixtures/browndust2-animation/progress-{card}.png"
        with Image.open(BytesIO(animation_png("visible"))) as controls, Image.open(fixture) as progress:
            controls.paste(progress, (635, 2630))
            data = BytesIO()
            controls.save(data, format="PNG")
            return data.getvalue()

    class ProgressAnimation(AnimationUI):
        def __init__(self):
            super().__init__((0, 5))
            # Zero hides only the progress strip during the first recheck for card two.
            # Playback controls stay visible across the later repeated and regressing indices.
            self.cards = iter([1] * 4 + [2, 0, 1] + [2] * 4 + [1] * 3 + [2] * 3 + [3] * 4)
            self.card = None
            self.tapped_cards = []

        def screenshot(self):
            if self.phase == "animation":
                self.card = next(self.cards, None)
                if self.card is None:
                    self.phase = "result"
                else:
                    self.animation_frames += 1
                    png = card_png(self.card) if self.card else animation_png("visible")
                    screen = Screenshot.from_png(png)
                    self.text[screen.fingerprint] = []
                    return screen
            return super().screenshot()

        def tap(self, x, y):
            if self.phase == "animation":
                self.tapped_cards.append(self.card)
            super().tap(x, y)

    ui = ProgressAnimation()
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    assert ui.tapped_cards == [1, 2, 3]
    assert ui.inputs.count(("commit", 1)) == 1
    assert result["autonomy"]["attempted"] == result["autonomy"]["observed"] == {"free_gacha": 5}
    assert result["workflow"]["submissions"]["equipment"]["receipt"]["frame_fingerprint"] == ui.result_frames[1]


@pytest.mark.parametrize("controls", ["absent", "obscured"])
def test_unrecognized_button_waits_for_natural_result(tmp_path, monkeypatch, controls):
    ui = AnimationUI(controls=controls)
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    assert ui.inputs == [("open", 0), ("commit", 0), ("return", 0), ("switch", 1)]
    assert result["workflow"]["submissions"]["costume"]["receipt"]["frame_fingerprint"] == ui.result_frames[0]


def test_natural_result_between_skip_proposal_and_dispatch_is_reviewed(tmp_path, monkeypatch):
    class FinishingAnimation(AnimationUI):
        def screenshot(self):
            if self.phase == "animation" and self.animation_frames == 1:
                self.phase = "result"
            return super().screenshot()

    ui = FinishingAnimation()
    result = run(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    assert ui.inputs == [("open", 0), ("commit", 0), ("return", 0), ("switch", 1)]
    assert result["workflow"]["submissions"]["costume"]["receipt"]["frame_fingerprint"] == ui.result_frames[0]


def test_fast_forward_does_not_settle_from_an_empty_category(tmp_path, monkeypatch):
    ui = AnimationUI(after_skip="category")
    result = run(tmp_path, monkeypatch, ui, steps=12)
    assert result["status"] == "stopped"
    assert ui.inputs == [("open", 0), ("commit", 0), ("skip", 0)]
    assert result["workflow"]["pending_submission"]
    assert result["workflow"]["submissions"]["costume"]["receipt"] is None
    assert not result["autonomy"]["observed"]


def test_uncertain_skip_is_not_replayed_after_restart(tmp_path, monkeypatch):
    class InterruptedAnimation(AnimationUI):
        show_transition = False

        def screenshot(self):
            if self.show_transition:
                self.show_transition = False
                screen = Screenshot.from_png(animation_png("black"))
                self.text[screen.fingerprint] = []
                return screen
            return super().screenshot()

    ui = InterruptedAnimation()
    ui.interrupt_skip = True
    first = run(tmp_path, monkeypatch, ui)
    assert first["status"] == "interrupted", first["reason"]
    original = first["autonomy"]["pending_action"]
    assert original["operation"] == "free_gacha" and original["dispatch_status"] == "runtime_returned"
    assert first["workflow"]["pending_submission"]
    ui.interrupt_skip = False
    ui.show_transition = True  # An uncertain tap stays spent even across an apparent gap.
    resumed = run(tmp_path, monkeypatch, ui, launch=True)
    assert resumed["status"] == "completed", resumed["reason"]
    assert ui.inputs == [("open", 0), ("commit", 0), ("skip", 0), ("return", 0), ("switch", 1)]
    receipt = resumed["workflow"]["submissions"]["costume"]["receipt"]
    assert receipt["assessment"]["action_id"] == original["id"]
    assert receipt["frame_fingerprint"] == ui.result_frames[0]
    assert resumed["autonomy"]["attempted"] == resumed["autonomy"]["observed"] == {"free_gacha": 2}


def test_animation_button_requires_a_pending_submission(tmp_path, monkeypatch):
    ui = AnimationUI()
    ui.phase = "animation"
    result = run(tmp_path, monkeypatch, ui, steps=3)
    assert result["status"] == "stopped" and not ui.inputs
    assert not result["autonomy"]["attempted"]
