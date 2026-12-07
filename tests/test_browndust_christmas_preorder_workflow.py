"""Exercise the Christmas preorder backdrop through the production task runner."""
import json
from pathlib import Path

import pytest

from test_browndust_batch_gacha import BatchUI, run
from test_browndust_christmas_poster_vision import christmas_poster_frame
from test_browndust_start_game import AlreadyOpenGame, start


DISMISS = "startup_dismiss_christmas_preorder"


class PosterUI(AlreadyOpenGame):
    def __init__(self, *, stays_open=False):
        super().__init__("poster")
        self.phase = self.landing
        self.remaining = [0, 0]
        self.stays_open = stays_open
        self.poster_captures = 0

    def screenshot(self):
        if self.phase == "poster":
            frames = ("step_011", "step_011_verified", "step_014", "step_016")
            step = frames[min(self.poster_captures, len(frames) - 1)]
            self.poster_captures += 1
            screen, spans = christmas_poster_frame(step)
            self.text[screen.fingerprint] = spans
            return screen
        return super().screenshot()

    def tap(self, x, y):
        if self.phase == "poster":
            assert 1700 <= x < 1780 and 1760 <= y < 1840
            assert self.poster_captures >= 2
            self.inputs.append(("dismiss", "poster"))
            if not self.stays_open:
                self.phase = "home"
            return
        super().tap(x, y)

    def back(self):
        pytest.fail("The Christmas poster must be dismissed from its backdrop")


@pytest.mark.parametrize("task", ["start_game", "daily_free_draw"])
@pytest.mark.parametrize("stays_open", [False, True], ids=["dismissed", "still-visible"])
def test_christmas_backdrop_is_tapped_once_and_checked(tmp_path, monkeypatch, task, stays_open):
    ui = PosterUI(stays_open=stays_open)
    if task == "start_game":
        result, = start(tmp_path, monkeypatch, ui)
        inputs = [("launch", "com.neowizgames.game.browndust2"), ("dismiss", "poster")]
    else:
        result = run(tmp_path, monkeypatch, ui)
        inputs = [("dismiss", "poster")]
        if not stays_open:
            inputs.extend([("navigate", "home"), ("switch", 1)])
    assert ui.inputs == inputs
    assert result["workflow"]["visits"][DISMISS] == 1
    assert result["api_calls"] == 0
    if stays_open:
        assert result["status"] == "stopped" and result["workflow"]["effect"]["status"] == "no_effect"
    else:
        assert result["status"] == "completed", result["reason"]


def test_poster_disappears_before_dispatch_without_tapping_the_lobby(tmp_path, monkeypatch):
    class VanishingPoster(PosterUI):
        def screenshot(self):
            if self.phase == "poster" and self.poster_captures == 1:
                self.phase = "home"
            return super().screenshot()

    ui = VanishingPoster()
    result, = start(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    assert ui.inputs == [("launch", "com.neowizgames.game.browndust2")]
    events = (Path(result["log_dir"]) / "actions.jsonl").read_text().splitlines()
    assert any(row.get("node") == DISMISS for row in map(json.loads, events))


@pytest.mark.parametrize("stays_open", [False, True], ids=["resume", "still-visible"])
def test_pending_draw_survives_poster_dismissal_and_stuck_poster(tmp_path, monkeypatch, stays_open):
    first = run(tmp_path, monkeypatch, BatchUI(fault="interrupt_after_submit"))
    original = first["autonomy"]["pending_action"]
    assert original["operation"] == "free_gacha" and original["dispatch_status"] == "unknown"
    ui = PosterUI(stays_open=stays_open)
    resumed = run(tmp_path, monkeypatch, ui, launch=True)
    assert ui.inputs.count(("dismiss", "poster")) == 1
    assert all(action not in {"open", "commit", "launch"} for action, _ in ui.inputs)
    assert resumed["autonomy"]["attempted"] == first["autonomy"]["attempted"]
    if stays_open:
        assert resumed["status"] == "stopped"
        assert resumed["autonomy"]["pending_action"] == original
        assert resumed["workflow"]["submissions"]["costume"]["receipt"] is None
    else:
        assert resumed["status"] == "completed", resumed["reason"]
        receipt = resumed["workflow"]["submissions"]["costume"]["receipt"]
        assert receipt["assessment"]["action_id"] == original["id"]
        assert receipt["basis"] == "local_workflow_recovered_receipt"
