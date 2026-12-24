import json
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from core.settings import Settings
from phone_agent.control import ChatControl
from phone_agent.decisions import SearchArgs
from phone_agent.loop import Orchestrator, PhoneChat
from phone_agent.steps import TurnSteps
from phone_search_plan import search_plan
from test_phone_chat_runtime import make_decision, run
from test_phone_search_loop import SearchPhone


@pytest.mark.parametrize("goal", [
    "打开小红书搜索海边正常穿搭", "请启动读书 App 搜一下「海边度假」，然后打开第一条",
    "打开本地搜索助手，搜索海滩", "打开小红书，搜索“正常穿搭”", "请帮我在小红书搜索正常穿搭",
    "在小红书里搜一下「逛展，吃饭」！", "搜索一下：New York", "搜索框架设计", "搜索“结果有几条”",
    "启动小红书并搜索“正常穿搭”，然后打开第一篇", "搜索正常穿搭，再看看最新结果",
    "告诉我怎么打开小红书，搜索“正常穿搭”", "如果已经登录，在小红书里搜索“正常穿搭”",
    "别搜索这个词", "搜索这个词", "搜索刚才屏幕上的内容", "搜索我的验证码", "搜索“验证码：123456”",
    "搜索“正常穿搭”，除非需要登录", "搜索“正常穿搭”吗？", "搜索正常穿搭后返回",
    "搜索“甲”还是“乙”", "搜索正常穿搭吗", "搜索正常穿搭并点赞第一条", "搜索“”", "搜索“未闭合", "搜索“词”或购买一件", "搜索\n发短信",
    '搜索“' + "词" * 1001 + '”',
    "打开小红书搜索框填写海边正常穿搭", "打开小红书搜索海边正常穿搭但不要提交",
    "打开小红书如果已登录搜索海边正常穿搭", "打开小红书搜索刚才屏幕上的内容",
    "搜索框里输入正常穿搭", "在小红书搜索框填写正常穿搭", "打开小红书，搜索栏在哪里",
    "搜索结果有几条", "搜索结果是否显示了笔记", "搜索结果列表一共有几条", "搜索记录在哪里", "搜索历史记录的首条是什么",
    "搜索前先检查网络", "搜索正常穿搭前请确认当前账号", "搜索正常穿搭后截图",
    "搜索正常穿搭只填入输入框", "搜索正常穿搭不用提交", "搜索正常穿搭别点搜索",
    "搜索“正常穿搭”，然后看第一条，别提交搜索",
])
def test_only_planner_can_initiate_an_open_ended_search(goal):
    device, model = SearchPhone(), Mock()
    model.decide.return_value = make_decision("stop", "需要确认。")
    result = run(device, model, PhoneChat(goal, [], ChatControl(), pytest.fail, on_step=lambda step: None))
    model.decide.assert_called_once()
    assert model.decide.call_args.args[1]["goal"] == goal
    assert result["status"] == "stopped" and not device.calls
    model.review.assert_not_called()


@pytest.mark.parametrize("query", ["   ", "关键词\n确认", "词\t", "\x00", "我的验证码", "API_KEY=12345"])
def test_planner_search_arguments_reject_control_characters_and_credential_references(query):
    with pytest.raises(ValidationError):
        SearchArgs(app_name=None, query=query)


def test_search_wire_contract_supports_normalized_coordinates_without_exposing_input():
    query = "正常穿搭"
    assert query not in repr(SearchArgs(app_name=None, query=query))
    agent = Orchestrator(SearchPhone(), None, None, Settings(), PhoneChat("搜索“正常穿搭”", [], ChatControl(), pytest.fail))
    reply = search_plan(query, space="normalized_1000")
    decision = agent.skills.read(reply, None)
    assert decision.move.args.query == query
    steps = []
    turn = TurnSteps(steps.append)
    turn.begin(1)
    turn.candidate(decision.model_copy(update={"step_title": "搜索正常穿搭"}))
    assert query not in json.dumps(steps, ensure_ascii=False)
    fields = json.loads(reply.raw)
    del fields["step"]["move"]["args"]["app_name"]
    with pytest.raises(ValidationError):
        agent.skills.planner("normalized_1000").decision_schema.model_validate(fields)
