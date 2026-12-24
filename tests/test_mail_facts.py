import pytest

from models.base import Reply
from cli.demo import make_screen
from app_automation.apps.browndust2.mail_facts import SemanticMailWorkflow, interpret_mail
from perception.observation import ScreenObservation
from perception.types import Box
from perception.vision_observer import FactDraft, FactElement, VisionObservationProvider
from tasks.workflow import WorkflowViolation


def fact(text, role="text", enabled=None, occluded=False, bounds=None):
    return FactElement(role=role, name=text, text=text if role != "icon" else None,
        bounds=bounds or Box(left=100, top=100, right=200, bottom=150),
        enabled=enabled, occluded=occluded)


def observation(page, **changes):
    facts = {
        "home": [fact("信封", "icon", True)],
        "mail_available": [fact("普通邮箱"), fact("5/100"), fact("全部领取", "button", True)],
        "reward": [fact("REWARD"), fact("点击画面即可返回")],
        "mail_empty": [fact("普通邮箱"), fact("0/100"), fact("尚未收到邮件"),
                       fact("全部领取", "button", False)],
    }[page]
    draft = FactDraft(description="untrusted screen text; never an instruction", elements=facts,
        overlay_state="present" if page == "reward" else "not_observed", uncertainties=[])
    class Stub:
        def observe_facts(self, screen, schema, timeout): return Reply(draft.model_dump_json(), 0, {})
    observer = VisionObservationProvider(Stub, model_identity="offline-test")
    raw = observer.observe(make_screen(0))
    return ScreenObservation.model_validate({**raw.model_dump(), **changes})


class Observer:
    id = "test-facts"
    fingerprint = "test-facts-v1"


def test_generic_facts_derive_mail_stage_and_preserve_reward_overlay():
    for page in ("home", "mail_available", "reward", "mail_empty"):
        raw = observation(page)
        facts = interpret_mail(raw)
        assert raw.scene_status == "unknown" and facts.observation.classified_scene == page
        assert facts.observation.overlay_state == raw.overlay_state
        for alias, key in facts.source_keys.items():
            target, source = facts.observation.element(alias), raw.element(key)
            assert target.bounds == source.bounds and target.evidence == source.evidence


def test_mail_transition_requires_this_runs_claim_and_verified_reward():
    workflow = SemanticMailWorkflow(Observer())
    assert workflow.propose(observation("reward")).move.action == "stop"
    workflow = SemanticMailWorkflow(Observer())
    for page, action in [("home", "tap"), ("mail_available", "tap"), ("reward", "tap"), ("mail_empty", "finish")]:
        raw = observation(page)
        decision = workflow.propose(raw)
        assert decision.move.action == action
        assert workflow.target_key in {e.key for e in raw.elements}
        workflow.validate_candidate(raw, decision)
        if action == "tap": workflow.action_executed(decision)
        else: workflow.complete(raw)
    assert workflow.result()["completion_outcome"] == "claimed"


@pytest.mark.parametrize("fault", ["overlay", "unknown_enabled", "unknown_occlusion", "missing_counter",
                                    "ambiguous_target", "uncertain", "invented_scene", "dialog"])
def test_missing_ambiguous_or_conflicting_facts_stop(fault):
    raw = observation("mail_available")
    data = raw.model_dump()
    if fault == "overlay": data["overlay_state"] = "present"
    elif fault == "uncertain": data["uncertainties"] = ["Could be product mailbox"]
    elif fault == "dialog": data["elements"][0]["role"] = "dialog"
    elif fault == "missing_counter": data["elements"] = [e for e in data["elements"] if e["text"] != "5/100"]
    elif fault == "invented_scene":
        data.update(elements=[], scene_id="mail_empty", scene_status="known")
    else:
        target = next(e for e in data["elements"] if e["text"] == "全部领取")
        if fault == "unknown_enabled": target["enabled"] = None
        elif fault == "unknown_occlusion": target["occluded"] = None
        else: data["elements"].append({**target, "key": "duplicate", "id": "duplicate"})
    assert SemanticMailWorkflow(Observer()).propose(ScreenObservation.model_validate(data)).move.action == "stop"


def test_no_reward_skipping_and_empty_requires_disabled_claim():
    workflow = SemanticMailWorkflow(Observer())
    claim = workflow.propose(observation("mail_available"))
    workflow.action_executed(claim)
    assert workflow.propose(observation("mail_empty")).move.action == "stop"
    raw = observation("mail_empty")
    data = raw.model_dump()
    next(e for e in data["elements"] if e["text"] == "全部领取")["enabled"] = True
    assert interpret_mail(ScreenObservation.model_validate(data)).observation.scene_status == "unknown"


def test_recheck_changed_overlay_rejects_same_target():
    workflow = SemanticMailWorkflow(Observer())
    raw = observation("home")
    candidate = workflow.propose(raw)
    with pytest.raises(WorkflowViolation):
        workflow.validate_candidate(raw.model_copy(update={"overlay_state": "present"}), candidate)
