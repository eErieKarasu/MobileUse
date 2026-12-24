import json

import pytest
from pydantic import ValidationError

from app_automation.composition import application_adapter
from cli.demo import make_decision, make_screen, safe_guard
from core.schemas import Decision
from runtime.policy import SafetyPolicy, SafetyViolation


@pytest.mark.parametrize("move", [
    {"action": "shell", "args": {"command": "rm -rf /"}},
    {"action": "home", "args": {}},
    {"action": "tap", "args": {"x": "450", "y": 300}},
    {"action": "tap", "args": {"x": True, "y": 300}},
    {"action": "tap", "args": {"x": -1, "y": 300}},
    {"action": "tap", "args": {"x": 450, "y": 300, "command": "adb shell"}},
    {"action": "back", "args": {"x": 0}},
    {"action": "wait", "args": {"seconds": 31}},
    {"action": "wait", "args": {"seconds": float("nan")}},
    {"action": "swipe", "args": {"x1": 0, "y1": 0, "x2": 3, "y2": 3, "duration": 99}},
])
def test_untrusted_action_rejected(move):
    payload = make_decision().model_dump()
    payload["move"] = move
    with pytest.raises(ValidationError):
        Decision.model_validate_json(json.dumps(payload))


def test_coordinates_must_match_real_screenshot():
    with pytest.raises(SafetyViolation, match="outside"):
        SafetyPolicy().validate(make_decision(args={"x": 900, "y": 300}), make_screen(0))


@pytest.mark.parametrize("risk", ["purchase", "recharge", "gacha", "sell", "dismantle", "rare_item", "unknown"])
def test_planner_risk_stops_locally(risk):
    with pytest.raises(SafetyViolation):
        SafetyPolicy().validate(make_decision(risks=[risk]), make_screen(0))


def test_guard_cannot_permit_a_declared_risk():
    with pytest.raises(SafetyViolation):
        SafetyPolicy().validate_guard(safe_guard(allow=True, risks=["purchase"]))


@pytest.mark.parametrize("resource", ["premium", "rare", "unknown", "natural_stamina"])
def test_resources_fail_closed(resource):
    with pytest.raises(SafetyViolation):
        SafetyPolicy().validate_guard(safe_guard(resource=resource))


def test_stamina_requires_task_opt_in():
    SafetyPolicy(adapter=application_adapter("browndust2", allow_natural_stamina=True)).validate_guard(
        safe_guard(resource="natural_stamina")
    )


def test_swipe_cannot_cross_protected_area():
    decision = make_decision("swipe", {"x1": 10, "y1": 300, "x2": 800, "y2": 300, "duration": 500})
    with pytest.raises(SafetyViolation, match="protected"):
        SafetyPolicy(blocked_regions=[[0.4, 0.4, 0.6, 0.6]]).validate(decision, make_screen(0))


def test_completion_requires_evidence():
    with pytest.raises(SafetyViolation, match="evidence"):
        SafetyPolicy().validate(make_decision("finish", completion_evidence=" "), make_screen(0))


def test_low_confidence_cannot_execute():
    with pytest.raises(SafetyViolation, match="confidence"):
        SafetyPolicy().validate(make_decision(confidence=0.5), make_screen(0))


@pytest.mark.parametrize("action", ["tap", "finish"])
def test_complete_bounds_required_even_on_an_unchanged_screen(action):
    from perception.freshness import FreshnessViolation, validate_freshness
    payload = make_decision(action).model_dump()
    payload["target_bounds"] = None
    with pytest.raises(ValidationError, match="require complete target_bounds"):
        Decision.model_validate(payload)
    bypassed = make_decision(action).model_copy(update={"target_bounds": None})
    with pytest.raises(SafetyViolation, match="bounding box"):
        SafetyPolicy().validate(bypassed, make_screen(0))
    screen = make_screen(0)
    with pytest.raises(FreshnessViolation, match="bounding box"):
        validate_freshness(screen, screen, screen, bypassed, safe_guard(), 0.015)
