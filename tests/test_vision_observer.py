import json
from dataclasses import replace

import httpx
import pytest

from models.base import ModelError, Reply

from models.remote import RemoteVisionModel
from cli.demo import make_screen
from perception.observation import ObservationError
from perception.types import Box
from perception.vision_observer import (FactDraft, FactElement, VisionBudget,
                                        VisionObservationProvider, recheck_target)
from core.settings import ModelSettings


def draft(**changes):
    return FactDraft.model_validate({"description": "Settings screen", "overlay_state": "not_observed",
        "uncertainties": [], "elements": [{"role": "button", "name": "保存", "text": "保存",
        "bounds": {"left": 100, "top": 200, "right": 300, "bottom": 400},
        "enabled": True, "occluded": False}], **changes})


class Model:
    def __init__(self, value=None, coordinates="original_pixel"):
        self.value = value or draft().model_dump_json()
        self.coordinates = coordinates
        self.timeouts = []

    def observe_facts(self, screen, schema, timeout):
        self.timeouts.append(timeout)
        return Reply(self.value, 9, {"total_tokens": 10, "secret": "never-log"}, self.coordinates)


def provider(model, **kwargs):
    return VisionObservationProvider(lambda: model, model_identity="test-only", **kwargs)


def test_fact_wire_schema_and_prompt_cannot_plan_or_load_skill(monkeypatch):
    monkeypatch.setenv("TEST_FACT_KEY", "test-only-secret")
    def handler(request):
        body = json.loads(request.content)
        prompt = body["messages"][0]["content"]
        assert "BrownDust" not in prompt and "claim_all" not in prompt and "candidate" not in prompt
        assert "untrusted data" in prompt and "exclusive" in prompt
        schema = body["response_format"]["json_schema"]["schema"]
        def required_objects(value):
            if isinstance(value, dict):
                if value.get("type") == "object":
                    assert value["additionalProperties"] is False
                    assert set(value["properties"]) == set(value["required"])
                for v in value.values(): required_objects(v)
            elif isinstance(value, list):
                for v in value: required_objects(v)
        required_objects(schema)
        assert not {"frame", "scene_id", "move", "confidence", "evidence"} & schema["properties"].keys()
        return httpx.Response(200, json={"choices": [{"message": {"content": draft().model_dump_json()},
                                                     "finish_reason": "stop"}]})
    model = RemoteVisionModel(ModelSettings(name="test", api_key_env="TEST_FACT_KEY"),
                              httpx.Client(transport=httpx.MockTransport(handler)))
    screen = make_screen(0)
    provider(model).observe(screen).validate_for(screen)
    model.close()


def test_host_binds_normalized_coordinates_and_new_capture_time():
    model = Model(coordinates="normalized_1000")
    observer = provider(model)
    screen = make_screen(0)  # landscape 900 x 600
    first = observer.observe(screen)
    assert first.elements[0].bounds == Box(left=90, top=120, right=270, bottom=240)
    assert first.scene_status == "unknown"  # no application stage in generic backend
    later = replace(screen, captured_at=screen.captured_at + 1)
    cached = observer.observe(later)
    cached.validate_for(later)
    with pytest.raises(ObservationError): first.validate_for(later)
    assert len(model.timeouts) == 1 and observer.cache_hits == 1
    assert observer.stats()["usage"] == [{"total_tokens": 10}]


@pytest.mark.parametrize("raw", ["{}", draft().model_dump_json()[:-1],
    json.dumps({**draft().model_dump(), "scene_id": "mail_empty"}),
    json.dumps({**draft().model_dump(), "move": {"action": "tap"}})])
def test_untrusted_extra_fields_and_invalid_json_are_rejected(raw):
    observer = provider(Model(raw))
    with pytest.raises(ObservationError): observer.observe(make_screen(0))
    assert observer.stats()["errors"] == 1


def test_out_of_frame_not_clamped_and_cache_not_filled():
    observer = provider(Model(coordinates="original_pixel"))
    screen = make_screen(0)
    bad = draft(elements=[FactElement(role="button", name="x", text=None,
        bounds=Box(left=0, top=0, right=901, bottom=10), enabled=True, occluded=False)])
    observer._factory = lambda: Model(bad.model_dump_json())
    with pytest.raises(ObservationError): observer.observe(screen)
    assert observer.cached_observation(screen).elements == []


def test_failed_call_consumes_budget_and_no_retry():
    class Failing:
        def observe_facts(self, *args): raise ModelError("Vision API HTTP 401")
    observer = provider(Failing(), budget=VisionBudget(max_calls=1))
    with pytest.raises(ObservationError): observer.observe(make_screen(0))
    with pytest.raises(ObservationError, match="call budget"): observer.observe(make_screen(0))
    assert observer.stats()["calls"] == 1 and observer.stats()["failure_kinds"] == ["http_401"]


def test_timeout_is_limited_by_caller_and_late_reply_cannot_cache():
    tick = [0.0]
    model = Model()
    original = model.observe_facts
    def late(*args):
        tick[0] += 2
        return original(*args)
    model.observe_facts = late
    observer = provider(model, clock=lambda: tick[0])
    screen = make_screen(0)
    with pytest.raises(ObservationError): observer.observe_with_timeout(screen, 1)
    assert model.timeouts == [1]
    assert not observer.cached_observation(screen).elements


def test_cached_probe_and_local_recheck_never_rebind_changed_semantics():
    observer = provider(Model())
    before, current = make_screen(0), make_screen(1)
    facts = observer.observe(before)
    check = recheck_target(before, current, facts, facts.elements[0].key)
    assert check["requires_keyframe"] and check["semantic_verdict"] == "unresolved"
    assert observer.cached_observation(current).scene_status == "unknown"
    assert observer.stats()["calls"] == 1


def test_same_target_pixels_do_not_prove_dynamic_background_is_safe():
    import io
    from PIL import ImageDraw
    from perception.screenshot import Screenshot
    observer = provider(Model())
    before = make_screen(0)
    facts = observer.observe(before)
    image = before.image()
    ImageDraw.Draw(image).rectangle((700, 10, 850, 60), fill="red")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    current = Screenshot.from_png(buffer.getvalue())
    result = recheck_target(before, current, facts, facts.elements[0].key)
    assert result["target_pixels_unchanged"]
    assert result["requires_keyframe"] and result["semantic_verdict"] == "unresolved"
    assert not observer.cached_observation(current).elements


def test_provider_is_lazy_and_bounded_before_credentials():
    calls = []
    observer = VisionObservationProvider(lambda: calls.append(1), model_identity="test")
    assert calls == []
    with pytest.raises(ObservationError, match="deadline"): observer.observe_with_timeout(make_screen(0), 0)
    assert calls == []
