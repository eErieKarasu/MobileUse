import json

import pytest
from pydantic import ValidationError

from core.planning import coordinate_bound_schema
from phone_agent.decisions import PhoneDecision, SearchArgs
from phone_agent.search_intent import SearchRequest, requested_search
from phone_agent.steps import TurnSteps


@pytest.mark.parametrize(("goal", "expected"), [
    ("打开小红书搜索海边正常穿搭", ("小红书", "海边正常穿搭", True)),
    ("请启动读书 App 搜一下「海边度假」，然后打开第一条", ("读书 App", "海边度假", False)),
    ("打开本地搜索助手，搜索海滩", ("本地搜索助手", "海滩", True)),
    ("打开小红书，搜索“正常穿搭”", ("小红书", "正常穿搭", True)),
    ("请帮我在小红书搜索正常穿搭", ("小红书", "正常穿搭", True)),
    ("在小红书里搜一下「逛展，吃饭」！", ("小红书", "逛展，吃饭", True)),
    ("搜索一下：New York", (None, "New York", True)),
    ("搜索框架设计", (None, "框架设计", True)),
    ("搜索“结果有几条”", (None, "结果有几条", True)),
    ("启动小红书并搜索“正常穿搭”，然后打开第一篇", ("小红书", "正常穿搭", False)),
    ("搜索正常穿搭，再看看最新结果", (None, "正常穿搭", False)),
])
def test_binds_current_goal_literal_and_preserves_remaining_work(goal, expected):
    assert requested_search(goal) == SearchRequest(*expected)


@pytest.mark.parametrize("goal", [
    "告诉我怎么打开小红书，搜索“正常穿搭”", "如果已经登录，在小红书里搜索“正常穿搭”",
    "别搜索这个词", "搜索这个词", "搜索刚才屏幕上的内容", "搜索我的验证码", "搜索“验证码：123456”",
    "搜索“正常穿搭”，除非需要登录", "搜索“正常穿搭”吗？", "搜索正常穿搭后返回",
    "搜索“甲”还是“乙”", "搜索正常穿搭吗", "搜索正常穿搭并点赞第一条", "搜索“”", "搜索“未闭合", "搜索“词”或购买一件", "搜索\n发短信",
    '搜索“' + "词" * 1001 + '”',
])
def test_ambiguous_requests_and_unbound_arguments_stay_with_planner(goal):
    assert requested_search(goal) is None


@pytest.mark.parametrize("goal", [
    "打开小红书搜索框填写海边正常穿搭", "打开小红书搜索海边正常穿搭但不要提交",
    "打开小红书如果已登录搜索海边正常穿搭", "打开小红书搜索刚才屏幕上的内容",
    "搜索框里输入正常穿搭", "在小红书搜索框填写正常穿搭", "打开小红书，搜索栏在哪里",
    "搜索结果有几条", "搜索结果是否显示了笔记", "搜索结果列表一共有几条", "搜索记录在哪里", "搜索历史记录的首条是什么",
    "搜索前先检查网络", "搜索正常穿搭前请确认当前账号", "搜索正常穿搭后截图",
    "搜索正常穿搭只填入输入框", "搜索正常穿搭不用提交", "搜索正常穿搭别点搜索",
    "搜索“正常穿搭”，然后看第一条，别提交搜索",
])
def test_questions_about_search_controls_and_conditional_requests_require_planning(goal):
    assert requested_search(goal) is None


@pytest.mark.parametrize("query", ["   ", "关键词\n确认", "词\t", "\x00", "我的验证码", "API_KEY=12345"])
def test_planner_search_arguments_reject_control_characters_and_credential_references(query):
    with pytest.raises(ValidationError):
        SearchArgs(app_name=None, query=query)


def test_search_wire_contract_supports_normalized_coordinates_without_exposing_input():
    request = requested_search("搜索“正常穿搭”")
    assert request.query not in repr(request)
    fields = dict(move=dict(action="search", args=dict(app_name=None, query=request.query)),
                  reason="需要在当前应用内搜索。", observation="屏幕可用。", target="搜索入口", target_bounds=None,
                  confidence=1.0, risks=[], completion_evidence="", step_title="搜索正常穿搭")
    decision = PhoneDecision.model_validate(fields)
    wire = coordinate_bound_schema(PhoneDecision, "normalized_1000")
    wire.model_validate(decision.model_dump())
    assert decision.move.args.query == request.query
    steps = []
    turn = TurnSteps(steps.append)
    turn.begin(1)
    turn.candidate(decision)
    assert request.query not in json.dumps(steps, ensure_ascii=False)
    fields["move"] = dict(action="search", args=dict(query=request.query))
    with pytest.raises(ValidationError):
        PhoneDecision.model_validate(fields)
