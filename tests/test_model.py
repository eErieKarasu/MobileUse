import json

import httpx
import pytest

from models.base import ModelError

from models.remote import RemoteVisionModel
from cli.demo import make_decision, make_screen
from core.settings import ModelSettings


def make_model(monkeypatch, handler, **config):
    monkeypatch.setenv("TEST_VISION_KEY", "test-only-secret")
    return RemoteVisionModel(ModelSettings(name="test-vision", api_key_env="TEST_VISION_KEY", **config),
                             httpx.Client(transport=httpx.MockTransport(handler)))


def test_image_and_schema_wire_format(monkeypatch):
    def handler(request):
        body = json.loads(request.content)
        assert request.url.path == "/v1/chat/completions"
        assert body["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
        assert body["response_format"]["json_schema"]["strict"] is True
        assert body["response_format"]["json_schema"]["schema"]["additionalProperties"] is False
        assert "tools" not in body
        return httpx.Response(200, json={"choices": [{"message": {"content": make_decision().model_dump_json()},
                                                      "finish_reason": "stop"}], "usage": {"total_tokens": 10}})
    model = make_model(monkeypatch, handler)
    reply = model.decide(make_screen(0), {"goal": "mail"}, 10)
    assert reply.usage["total_tokens"] == 10
    model.close()


@pytest.mark.parametrize("status,retryable", [(401, False), (400, False), (429, True), (503, True), (302, False)])
def test_http_error_does_not_expose_credentials(monkeypatch, status, retryable):
    model = make_model(monkeypatch, lambda req: httpx.Response(status, text="test-only-secret"))
    with pytest.raises(ModelError) as error:
        model.decide(make_screen(0), {}, 10)
    assert error.value.retryable is retryable
    assert "test-only-secret" not in str(error.value)
    model.close()


@pytest.mark.parametrize("choice", [
    {"message": {"refusal": "No", "content": None}, "finish_reason": "stop"},
    {"message": {"content": "{}"}, "finish_reason": "length"},
    {"message": {"content": "{}"}, "finish_reason": "tool_calls"},
])
def test_refusal_and_incomplete_outputs_fail_closed(monkeypatch, choice):
    model = make_model(monkeypatch, lambda req: httpx.Response(200, json={"choices": [choice]}))
    with pytest.raises(ModelError):
        model.decide(make_screen(0), {}, 10)
    model.close()
