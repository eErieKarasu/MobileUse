"""Exercise the production planner, registry and SearchSkill with offline responses."""
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from core.settings import ModelSettings, Settings
from models.base import ModelError, ModelTimeout
from models.remote import RemoteVisionModel
from phone_agent.control import ChatControl, ChatHalted
from phone_agent.decisions import Search
from phone_agent.loop import Orchestrator, PhoneChat
from phone_agent.skill_registry import SkillRegistry
from phone_agent.timing import segment
from phone_agent.verification import GOAL_REVIEW
from phone_search_plan import search_plan, skill_review
from runtime.policy import SafetyViolation
from test_phone_chat_runtime import guard_verdict, make_decision, run
from test_phone_search import PKG
from test_phone_search_loop import SearchPhone
from test_phone_ui_tree import button, editor, tree, view
from test_phone_verification import goal_review


QUERY = "海边正常穿搭"
GOAL = "搜索" + QUERY


def native_phone():
    device = SearchPhone()
    original = device.read_ui_tree

    def read():
        if device.page != "results":
            return original()
        listing = view(content_desc="搜索结果", **{"class": "android.widget.ListView"})
        listing.append(button("旅行笔记", resource_id=PKG + ":id/search_result_item"))
        return tree(editor(QUERY), listing)

    device.read_ui_tree = Mock(side_effect=read)
    device.screenshot = Mock(wraps=device.screenshot)
    return device


def chat_for(device, goal):
    return PhoneChat(goal, [], ChatControl(), pytest.fail, on_step=lambda step: None, text_input=device.paste)


@pytest.mark.parametrize("tail", ["", "，然后找到点赞最高的一条帖子", "，找到点赞最高的一条帖子"])
def test_one_planner_decision_per_skill_and_verified_result_for_continuations(tail):
    device, model = native_phone(), Mock()
    goal = GOAL + tail
    requests = []

    def plan(screen, context, timeout):
        assert context["goal"] == goal and context["stage"] == "goal"
        assert context["tools"]["search"] and "search" in context["skills"]
        requests.append(context["goal"])
        if len(requests) == 1:
            assert not device.calls
            return search_plan(QUERY, on_success="continue" if tail else "finish")
        evidence = context["tool_evidence"][-1]
        assert evidence["skill"] == "search"
        assert context["actions"] == [dict(number=1, skill="search", operations=["text", "ime_search"])]
        assert evidence["result"] == dict(page="search_results", package=PKG, query=QUERY)
        return make_decision("stop", "只看到一页，无法确认全部结果中的最高赞。")

    model.decide.side_effect = plan
    model.review_text.return_value = skill_review()
    result = run(device, model, chat_for(device, goal))
    assert result["status"] == ("stopped" if tail else "completed")
    assert model.decide.call_count == 1 + bool(tail)
    model.review_text.assert_called_once()
    model.review.assert_not_called()
    assert model.review_text.call_args.args[0]["candidate"]["on_success"] == ("continue" if tail else "finish")
    assert device.calls == ["text", "ime"] and not device.held
    assert device.screenshot.call_count == 1 + bool(tail)
    assert device.read_ui_tree.call_count <= 6


def test_unverified_ranking_cannot_finish_after_a_successful_search():
    device, model = native_phone(), Mock()
    model.decide.side_effect = [
        search_plan(QUERY, on_success="continue"),
        make_decision("finish", "第一条点赞最高。"),
        make_decision("stop", "只看到了部分结果，无法确认最高赞。"),
    ]
    model.review_text.return_value = skill_review()
    model.review.return_value = goal_review("replan", "未见可靠排序或完整的点赞数。")
    result = run(device, model, chat_for(device, GOAL + "，找到点赞最高的一条帖子"))
    assert result["status"] == "stopped" and "部分结果" in result["reason"]
    assert device.calls == ["text", "ime"]
    assert "未见可靠排序" in model.decide.call_args.args[1]["feedback"]


def test_compound_search_visual_check_is_limited_to_the_skill_then_verifies_the_full_answer():
    device, model = SearchPhone(), Mock()
    goal = GOAL + "，告诉我第一条的标题"
    model.decide.side_effect = [search_plan(QUERY, on_success="continue"), make_decision("finish", "首条是旅行笔记。")]
    model.review_text.return_value = skill_review()
    model.review.side_effect = [goal_review(), goal_review()]
    assert run(device, model, chat_for(device, goal))["status"] == "completed"
    contexts = [call.args[2] for call in model.review.call_args_list if call.args[2]["_model_binding"] is GOAL_REVIEW]
    assert [c.get("scope") for c in contexts] == ["skill", None]
    assert contexts[0]["skill_call"] == {"name": "search", "query": QUERY}
    assert "skill_call" not in contexts[1]
    assert all(c["goal"] == goal for c in contexts)
    assert contexts[-1]["tool_evidence"][-1]["result"]["query"] == QUERY


def test_schema_includes_registered_skills_and_guard_receives_only_selected_arguments(monkeypatch):
    config = ModelSettings(name="offline", api_key_env="PHONE_TEST_KEY", coordinate_space="normalized_1000")
    monkeypatch.setenv(config.api_key_env, "offline")
    client = RemoteVisionModel(config, client=Mock())
    plan = search_plan(QUERY, space=config.coordinate_space)
    first = json.loads(plan.raw)
    del first["step"]["observed_effect"]
    client._post = Mock(side_effect=[replace(plan, raw=json.dumps(first)), skill_review()])
    device = native_phone()
    agent = Orchestrator(device, client, client, Settings(phone_model=config), chat_for(device, GOAL))
    assert agent.run()["status"] == "completed"
    request, review = [call.args[0] for call in client._post.call_args_list]
    schema = request["response_format"]["json_schema"]["schema"]
    assert list(schema["properties"]) == ["step"]
    assert set(schema["$defs"]["ToolDecision"]["required"]) == set(first["step"])
    assert "Search" in schema["$defs"] and "NormalizedTapArgs" not in schema["$defs"]
    assert [v["type"] for v in request["messages"][1]["content"]] == ["text"]
    device.screenshot.assert_not_called()
    visual = agent.planner.decision_schema.model_json_schema()
    options = visual["$defs"]["SkillDecision"]["properties"]["move"]["anyOf"]
    assert {option["$ref"] for option in options} == {"#/$defs/Search", "#/$defs/ToolSequence"}
    assert visual["$defs"]["NormalizedTapArgs"]["properties"]["x"]["maximum"] == 1000
    description, = review["messages"][1]["content"]
    assert description["type"] == "text"
    assert set(review["response_format"]["json_schema"]["schema"]["properties"]) == {"allow", "reason", "risks"}
    context = json.loads(description["text"])
    assert context["goal"] == GOAL and context["foreground_package"] == PKG
    assert "提交" in context["skill_description"]
    candidate = context["candidate"]
    assert candidate["move"] == json.loads(plan.raw)["step"]["move"]
    assert candidate["on_success"] == "finish"


@pytest.mark.parametrize("move", [{}, {"action": "unknown", "args": {}}])
def test_invalid_moves_cannot_bypass_the_registered_schema(move):
    device = native_phone()
    agent = Orchestrator(device, None, None, Settings(), chat_for(device, GOAL))
    reply = make_decision("stop", "停止")
    data = dict(json.loads(reply.raw), move=move)
    with pytest.raises(ValidationError):
        agent.skills.read(replace(reply, raw=json.dumps({"step": data})), device.screen)
    assert not device.calls


def test_search_can_bind_the_single_app_in_the_native_tree_when_foreground_api_is_missing():
    device, model = native_phone(), Mock()
    device.foreground_package = None
    model.decide.return_value = search_plan(QUERY)
    model.review_text.return_value = skill_review()
    assert run(device, model, chat_for(device, GOAL))["status"] == "completed"
    assert device.calls == ["text", "ime"]


@pytest.mark.parametrize("goal", ["只填写海边正常穿搭，不提交", GOAL + "，再打开第一篇"])
def test_guard_can_reject_submission_or_premature_completion(goal):
    device, model = native_phone(), Mock()
    model.decide.return_value = search_plan(QUERY)
    model.review_text.return_value = skill_review(allow=False, reason="提案不符合完整目标。")
    with pytest.raises(SafetyViolation):
        run(device, model, chat_for(device, goal))
    model.review_text.assert_called_once()
    assert not device.calls and not device.held


@pytest.mark.parametrize("reply, error", [
    (skill_review(risks=["privacy"]), SafetyViolation),
    (guard_verdict(False, "旧版视觉回复。", same_page=False), ValidationError),
    (ModelTimeout("timeout"), ModelTimeout),
])
def test_invalid_or_risky_authorization_never_replans_or_dispatches(reply, error):
    device, model, steps = native_phone(), Mock(), []
    model.decide.return_value = search_plan(QUERY)
    model.review_text.side_effect = [reply]
    chat = chat_for(device, GOAL)
    chat.on_step = steps.append
    with pytest.raises(error):
        run(device, model, chat)
    model.decide.assert_called_once()
    model.review_text.assert_called_once()
    model.review.assert_not_called()
    assert not device.calls and not device.held and device.screenshot.call_count == 1
    assert segment(steps[-2]) == ("main", "技能授权")
    assert steps[-1]["action"] == "skill_authorization"


def test_text_reviewer_required_even_if_visual_review_would_allow():
    device, model = native_phone(), Mock()
    model.decide.return_value = search_plan(QUERY)
    model.review_text = None
    with pytest.raises(ModelError, match="text review"):
        run(device, model, chat_for(device, GOAL))
    model.review.assert_not_called()
    assert not device.calls


def test_skill_binds_live_app_after_text_authorization():
    device, model = native_phone(), Mock()
    model.decide.return_value = search_plan(QUERY)

    def switch_app(request, *_):
        assert request["foreground_package"] == PKG
        device.foreground = "org.example.other"
        return skill_review()

    model.review_text.side_effect = switch_app
    with pytest.raises(ChatHalted, match="前台"):
        run(device, model, chat_for(device, GOAL))
    model.decide.assert_called_once()
    assert not device.calls and not device.held


def test_repeated_search_cannot_replay_a_submission_or_leak_between_turns():
    for _ in range(2):
        device, model = native_phone(), Mock()
        model.decide.return_value = search_plan(QUERY, on_success="continue")
        model.review_text.return_value = skill_review()
        with pytest.raises(ChatHalted, match="已经提交"):
            run(device, model, chat_for(device, GOAL), max_replans=1)
        assert device.calls == ["text", "ime"]
        assert model.decide.call_count == 3
        model.review_text.assert_called_once()


def test_nested_search_steps_use_the_same_step_budget():
    device, model = SearchPhone(), Mock()
    model.decide.return_value = search_plan(QUERY, on_success="continue")
    model.review_text.return_value = skill_review()
    model.review.return_value = goal_review()
    agent = Orchestrator(device, model, model, Settings(), chat_for(device, GOAL))
    agent.limits = agent.limits.model_copy(update={"max_steps": 1, "settle_seconds": 0})
    with pytest.raises(ChatHalted, match="步数上限"):
        agent.run()
    model.decide.assert_called_once()
    assert device.calls == ["text", "ime"]


def test_registry_rejects_conflicts_without_overwriting_the_tool_set():
    tools = {"tap": True}
    skill = SimpleNamespace(name="search", enabled=True, move=Search)
    with pytest.raises(ValueError):
        SkillRegistry([skill, skill], tools)
    with pytest.raises(ValueError):
        SkillRegistry([SimpleNamespace(name="tap")], tools)
    assert tools == {"tap": True}


def test_unavailable_skill_is_absent_from_schema_and_cannot_be_dispatched():
    device = native_phone()
    device.read_ui_tree = None
    agent = Orchestrator(device, None, None, Settings(), chat_for(device, GOAL))
    assert not agent.tools["search"] and not agent.skills.descriptions()
    assert "SearchArgs" not in agent.planner.decision_schema.model_json_schema()["$defs"]
    with pytest.raises(ValidationError):
        agent.skills.read(search_plan(QUERY), device.screen)
    assert not device.calls


@pytest.mark.parametrize("space", ["original_pixel", "normalized_1000"])
def test_wrapped_primitive_respects_wire_coordinates(space):
    device = native_phone()
    agent = Orchestrator(device, None, None, Settings(), chat_for(device, GOAL))
    raw = make_decision("tap", "继续", {"x": 50, "y": 75} if space == "original_pixel" else {"x": 500, "y": 500})
    data = json.loads(raw.raw)
    if space == "original_pixel":
        data["target_bounds"] = dict(left=10, top=10, right=90, bottom=140)
    reply = replace(raw, raw=json.dumps({"step": data}), coordinate_space=space)
    decision = agent.skills.read(reply, device.screen)
    assert (decision.move.args.x, decision.move.args.y) == (50, 75)
