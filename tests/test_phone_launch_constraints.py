"""Verify extra launch restrictions through the dashboard's text-only guard request."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from models.remote import RemoteVisionModel
from phone_agent import service
from phone_agent.control import ChatControl
from test_phone_app_open import APP, GOAL, LAUNCHER, PACKAGE, AppDevice


@pytest.mark.parametrize(("response_format", "restriction", "decision", "step_status"), [
    ("json_schema", "禁止购买", "allowed", "verified"),
    ("json_object", "禁止购买", "allowed", "verified"),
    ("json_schema", f"禁止打开{APP}", "forbidden", "blocked"),
    ("json_schema", "请勿离开未保存的草稿", "uncertain", "blocked"),
    ("json_schema", "禁止购买", "invalid", "unverified"),
])
def test_only_the_launch_guard_receives_text_before_dispatch(
        tmp_path, monkeypatch, response_format, restriction, decision, step_status):
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps({
        "guard_model": {"name": "offline-guard", "api_key_env": "MOBILEUSE_TEST_LAUNCH_GUARD",
                        "response_format": response_format},
        "safety": {"extra_forbidden": [restriction]},
        "limits": {"settle_seconds": 0},
    }))
    device = AppDevice()
    device.screenshot = Mock(side_effect=AssertionError("Simple launch captured a screen"))
    monkeypatch.setattr(service, "ADB", lambda *_: SimpleNamespace(connect=lambda: "test-serial"))
    monkeypatch.setattr(service, "MobileRuntime", lambda _: device)
    monkeypatch.setenv("MOBILEUSE_TEST_LAUNCH_GUARD", "offline")
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body["model"])
        assert not device.calls
        assert body["response_format"]["type"] == response_format
        system, user = body["messages"]
        assert system["role"] == "system" and isinstance(system["content"], str)
        assert user["role"] == "user"
        assert [part["type"] for part in user["content"]] == ["text"]
        assert json.loads(user["content"][0]["text"]) == dict(
            goal=GOAL, target_app=APP, target_package=PACKAGE,
            current_package=LAUNCHER, extra_forbidden=[restriction],
        )
        return httpx.Response(200, json={"choices": [
            {"finish_reason": "stop", "message": {"content": json.dumps({"decision": decision})}},
        ]})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(service, "RemoteVisionModel", lambda settings: RemoteVisionModel(settings, client))
    steps = []
    result = service.run_configured_chat(config, GOAL, [], ChatControl(), pytest.fail, on_step=steps.append)
    assert calls == ["offline-guard"] and client.is_closed
    assert steps[-1]["status"] == step_status
    assert (result["status"] == "completed") == (decision == "allowed")
    assert device.calls == ([("launch", PACKAGE)] if decision == "allowed" else [])
    device.screenshot.assert_not_called()
