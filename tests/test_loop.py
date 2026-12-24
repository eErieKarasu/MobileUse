import json
import time

import pytest

from runtime.engine import Agent
from models.base import ModelError, Reply
from runtime.runlog import RunLog
from cli.demo import DemoModel, DemoRuntime, make_decision, make_screen, safe_guard
from mobile.adb import DeviceError
from perception.screenshot import ScreenshotError
from runtime.policy import SafetyPolicy
from core.settings import Limits


class ScriptModel:
    def __init__(self, decisions, verdict=None):
        self.decisions = list(decisions)
        self.verdict = verdict or safe_guard()
        self.calls = 0

    def decide(self, screen, context, timeout):
        self.calls += 1
        decision = self.decisions.pop(0)
        if isinstance(decision, Exception):
            raise decision
        return Reply(decision if isinstance(decision, str) else decision.model_dump_json(), 1, {})

    def review(self, screen, decision, context, timeout):
        return Reply(self.verdict.model_dump_json(), 1, {})


def run(tmp_path, device=None, model=None, limits=None, **kwargs):
    device = device or DemoRuntime()
    model = model or DemoModel()
    log = RunLog(tmp_path, "test_game", "mail_reward")
    agent = Agent(device, model, model, limits or Limits(settle_seconds=0, retry_delay_seconds=0),
                  SafetyPolicy(), log)
    result = agent.run(goal="领取邮件", package="com.test.game", task_id="mail_reward",
                       extra_forbidden=[], **kwargs)
    events = [json.loads(line) for line in log.events_path.read_text().splitlines()]
    assert json.loads((log.path / "result.json").read_text()) == result
    return result, events, device


def test_closed_loop_observes_completion_after_two_inputs(tmp_path):
    result, events, device = run(tmp_path)
    assert result["status"] == "completed"
    assert result["executed_actions"] == len(device.actions) == 2
    assert result["steps"] == 3 and result["api_calls"] == 6
    assert events[-1]["event"] == "task_end"
    assert any(e["event"] == "action_requested" for e in events)


def test_guard_blocks_even_when_planner_claims_safety(tmp_path):
    result, _, device = run(tmp_path, model=DemoModel("unsafe"))
    assert result["status"] == "stopped" and "guard rejected" in result["reason"]
    assert not device.actions


def test_dry_run_never_launches_or_taps(tmp_path):
    result, events, device = run(tmp_path, dry_run=True, launch=True)
    assert result["status"] == "dry_run" and not device.actions
    assert not any(e["event"] == "action_requested" for e in events)


def test_transient_api_error_retries_without_duplicate_input(tmp_path):
    model = ScriptModel([ModelError("429", retryable=True), make_decision(), make_decision("finish")])
    result, events, device = run(tmp_path, model=model)
    assert result["status"] == "completed" and len(device.actions) == 1
    assert len([e for e in events if e["event"] == "api_error"]) == 1


def test_auth_error_is_not_retried(tmp_path):
    model = ScriptModel([ModelError("401", retryable=False)])
    result, _, device = run(tmp_path, model=model)
    assert result["status"] == "stopped" and model.calls == 1 and not device.actions


def test_three_bad_json_outputs_stop(tmp_path):
    model = ScriptModel(["not json"] * 3)
    result, _, device = run(tmp_path, model=model)
    assert result["status"] == "stopped" and model.calls == 3 and not device.actions


def test_adb_failure_is_not_replayed(tmp_path):
    class FailingDevice(DemoRuntime):
        def tap(self, x, y):
            self.actions.append(("attempt",))
            raise DeviceError("Device disconnected during input")
    result, events, device = run(tmp_path, device=FailingDevice())
    assert result["status"] == "stopped" and len(device.actions) == 1
    assert any(e.get("outcome") == "unknown" for e in events)


def test_screenshot_failure_stops_without_api(tmp_path):
    class FailingDevice(DemoRuntime):
        def screenshot(self):
            raise ScreenshotError("Invalid screenshot")
    result, _, device = run(tmp_path, device=FailingDevice())
    assert result["status"] == "stopped" and result["api_calls"] == 0 and not device.actions


def test_new_popup_during_api_calls_blocks_stale_coordinates(tmp_path):
    class ChangingDevice(DemoRuntime):
        def screenshot(self):
            screen = make_screen(self.stage)
            self.stage += 1
            return screen
    result, _, device = run(tmp_path, device=ChangingDevice())
    assert "Screen changed" in result["reason"] and not device.actions


def test_deadline_after_slow_model_prevents_action(tmp_path):
    class SlowModel(DemoModel):
        def decide(self, *args):
            time.sleep(0.03)
            return super().decide(*args)
    result, _, device = run(tmp_path, model=SlowModel(), limits=Limits(max_seconds=0.02))
    assert result["status"] == "stopped" and "time limit" in result["reason"] and not device.actions


def test_finish_rejected_without_guard_confirmation(tmp_path):
    model = ScriptModel([make_decision("finish")], safe_guard(completion_verified=False))
    result, _, device = run(tmp_path, model=model)
    assert "Completion not independently verified" in result["reason"] and not device.actions


def test_model_stop_is_never_executed(tmp_path):
    result, _, device = run(tmp_path, model=ScriptModel([make_decision("stop")]))
    assert result["status"] == "stopped" and result["api_calls"] == 1 and not device.actions


def test_step_limit_is_not_completion(tmp_path):
    result, _, _ = run(tmp_path, limits=Limits(max_steps=1, settle_seconds=0))
    assert result["status"] == "stopped" and result["reason"] == "Maximum steps reached"


def test_repeated_actions_stop_before_third_input(tmp_path):
    result, _, device = run(tmp_path, model=ScriptModel([make_decision()] * 3))
    assert "action cycle" in result["reason"] and len(device.actions) == 2


def test_unchanged_screens_stop_even_with_different_coordinates(tmp_path):
    class FrozenDevice(DemoRuntime):
        def tap(self, x, y):
            self.actions.append((x, y))
    decisions = [make_decision(args={"x": x, "y": 300}) for x in (400, 410, 420, 430)]
    result, _, device = run(tmp_path, device=FrozenDevice(), model=ScriptModel(decisions))
    assert "Screen unchanged" in result["reason"] and len(device.actions) == 3


def test_interrupt_writes_result(tmp_path):
    class InterruptedModel(DemoModel):
        def decide(self, *args):
            raise KeyboardInterrupt()
    result, _, _ = run(tmp_path, model=InterruptedModel())
    assert result["status"] == "interrupted"


def test_wrong_foreground_is_saved_but_never_sent_to_model(tmp_path):
    class WrongApp(DemoRuntime):
        def assert_foreground(self, package):
            raise DeviceError("Wrong foreground app")
    result, _, device = run(tmp_path, device=WrongApp())
    assert result["api_calls"] == 0 and not device.actions
    assert result["last_screenshot"] == "step_001.png"


def test_repeated_two_action_cycle(tmp_path):
    class AnimatedDevice(DemoRuntime):
        def tap(self, x, y):
            self.actions.append((x, y))
            self.stage = 1 - self.stage
    decisions = [make_decision(args={"x": x, "y": 300}) for x in (400, 410) * 3]
    result, _, device = run(tmp_path, device=AnimatedDevice(), model=ScriptModel(decisions))
    assert "action cycle" in result["reason"] and len(device.actions) == 5


def test_loop_converts_normalized_proposal_before_dispatch(tmp_path):
    class NormalizedModel(ScriptModel):
        def decide(self, *args):
            reply = super().decide(*args)
            reply.coordinate_space = "normalized_1000"
            return reply
    bounds = {"left": 333, "top": 400, "right": 667, "bottom": 600}
    model = NormalizedModel([make_decision(args={"x": 500, "y": 500}, target_bounds=bounds),
                             make_decision("finish", target_bounds=bounds)])
    result, events, device = run(tmp_path, model=model)
    assert result["status"] == "completed" and device.actions == [("tap", 450, 300)]
    raw = next(e for e in events if e["event"] == "api_reply")
    assert json.loads(raw["raw"])["move"]["args"]["x"] == 500
    assert raw["coordinate_space"] == "normalized_1000"
