"""Exercise action-bound goal checks through the public phone task runner."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from phone_agent.loop import ChatControl, ChatHalted, PhoneChat
from phone_agent.verification import GOAL_REVIEW
from test_phone_app_open import AppDevice
from test_phone_chat_runtime import Device, frame, guard_verdict, make_decision, run
from test_phone_verification import goal_review


INPUT_REVIEW = guard_verdict(False, "当前控件可操作。")


def check(criteria, answer, *, compare=False):
    return dict(success_criteria=criteria, candidate_answer=answer, compare_with_before=compare, foreground_app=None)


def scripted(plans, reviews):
    return SimpleNamespace(decide=Mock(side_effect=plans), review=Mock(side_effect=reviews))


def toggle(candidate):
    return make_decision("tap", "切换开关。", {"x": 500, "y": 500}, goal_check=candidate)


def test_open_airplane_mode_is_verified_as_a_setting_on_the_original_action_row():
    goal, steps = "打开飞行模式", []
    candidate = check("飞行模式开关显示已启用。", "飞行模式已打开。")
    device = AppDevice(resolved=None)
    model = scripted([toggle(candidate)], [INPUT_REVIEW, goal_review(reason="飞行模式开关已启用。")])
    result = run(device, model, PhoneChat(goal, [], ChatControl(), pytest.fail, on_step=steps.append))
    model.decide.assert_called_once()
    assert "visual_app_hint" not in model.decide.call_args.args[1]
    assert result == {"status": "completed", "reason": candidate["candidate_answer"]}
    assert device.calls == [(50, 75)]
    before, after = model.review.call_args_list
    assert before.args[0].fingerprint != after.args[0].fingerprint
    assert after.args[2]["_model_binding"] is GOAL_REVIEW
    assert "_reference_screen" not in after.args[2] and after.args[2]["goal"] == goal
    assert [(s["number"], s["action"], s["status"]) for s in steps if s["status"] in {"verifying", "verified"}] == [
        (1, "tap", "verifying"), (1, "tap", "verified")]


@pytest.mark.parametrize("goal", ["打开这本书", "打开刚才那篇文章", "打开微信读书看当前章节"])
def test_open_content_request_reaches_visual_planning_with_the_entire_goal(goal):
    device = AppDevice(resolved=None)
    model = scripted([make_decision("stop", "需要明确页面位置。")], [])
    result = run(device, model, PhoneChat(goal, [], ChatControl(), pytest.fail))
    model.decide.assert_called_once()
    assert model.decide.call_args.args[1]["goal"] == goal
    assert result["status"] == "stopped" and not device.calls


def test_home_as_an_intermediate_step_contributes_system_evidence_to_the_full_goal():
    device, steps = Device(), []
    device.desktop_state = lambda remaining: SimpleNamespace(kind="launcher" if device.calls else "away")
    goal = "返回桌面并告诉我有几个文件夹"
    candidate = check("桌面有两个文件夹。", "有两个文件夹。")
    model = scripted([make_decision("home", "回到桌面。", goal_check=candidate)],
                     [INPUT_REVIEW, goal_review(reason="桌面上可见两个文件夹。")])
    result = run(device, model, PhoneChat(goal, [], ChatControl(), pytest.fail, on_step=steps.append))
    assert result["reason"] == candidate["candidate_answer"] and device.calls == ["home"]
    assert model.review.call_args.args[2]["tool_evidence"][0]["action"] == "home"


def test_swipe_verifies_direction_using_the_exact_before_input_frame():
    device, steps = Device(), []
    before = device.screen
    def swipe(**args):
        assert device.held
        device.calls.append(args)
        device.screen = frame("blue")
    device.swipe = swipe
    goal = "把列表往下翻一屏"
    candidate = check("前一屏的首项移出视野，当前屏幕出现后续列表项。", "列表已向下翻动。", compare=True)
    move = make_decision("swipe", "向上滑动列表。", {"x1": 500, "y1": 800, "x2": 500, "y2": 200, "duration": 380},
                         goal_check=candidate)
    model = scripted([move], [INPUT_REVIEW, goal_review(reason="对比前后画面已出现后续条目。")])
    result = run(device, model, PhoneChat(goal, [], ChatControl(), pytest.fail, on_step=steps.append))
    screen, _, context, _ = model.review.call_args.args
    assert context["_reference_screen"] is before and screen is device.screen and screen is not before
    assert context["goal_check"] == candidate and context["goal"] == goal
    model.decide.assert_called_once()
    assert result["status"] == "completed" and len(device.calls) == 1
    assert steps[-1]["action"] == "swipe" and steps[-1]["status"] == "verified"


def test_partial_goal_replans_a_different_action_and_only_releases_the_complete_answer():
    device, steps = Device(), []
    goal = "进入显示设置，并告诉我休眠时间"
    partial = check("已打开设置。", "已打开设置。")
    complete = check("已进入显示设置并看见休眠时长与单位。", "休眠时间是 5 分钟。")
    def swipe(**args):
        assert device.held
        device.calls.append("swipe")
        device.screen = frame("green")
    device.swipe = swipe

    def plan(screen, context, timeout):
        assert context["goal"] == goal
        if not device.calls:
            return toggle(partial)
        assert "时长" in context["feedback"] and device.calls == [(50, 75)]
        return make_decision("swipe", "向上滑动，查看下方的休眠时间。",
                             {"x1": 500, "y1": 800, "x2": 500, "y2": 200, "duration": 350}, goal_check=complete)

    model = scripted(plan, [INPUT_REVIEW, goal_review("replan", "当前只看到设置页，尚未核对时长。"),
                            INPUT_REVIEW, goal_review(reason="屏幕休眠一行显示 5 分钟。")])
    result = run(device, model, PhoneChat(goal, [], ChatControl(), pytest.fail, on_step=steps.append))
    assert result == {"status": "completed", "reason": complete["candidate_answer"]}
    assert device.calls == [(50, 75), "swipe"] and model.decide.call_count == 2
    assert all(call.args[2]["goal"] == goal for call in model.review.call_args_list)
    final = {s["number"]: s for s in steps}
    assert [(s["action"], s["status"]) for s in final.values()] == [("tap", "executed"), ("swipe", "verified")]


@pytest.mark.parametrize(("state", "reviews", "reason"), [
    ("loading", 3, "正在显示加载指示。"),
    ("handoff", 1, "验证码 123456"),
])
def test_loading_budget_and_handoff_both_stop_without_repeating_input(state, reviews, reason):
    device, steps = Device(), []
    candidate = check("显示结果页。", "已进入结果页。")
    model = scripted([toggle(candidate)], [INPUT_REVIEW] + [goal_review(state, reason)] * reviews)
    with pytest.raises(ChatHalted) as stopped:
        run(device, model, PhoneChat("进入结果页", [], ChatControl(), pytest.fail, on_step=steps.append))
    model.decide.assert_called_once()
    assert model.review.call_count == reviews + 1 and device.calls == [(50, 75)] and not device.held
    assert {s["number"] for s in steps} == {1} and steps[-1]["status"] == "unverified"
    assert "123456" not in repr(steps) and "123456" not in str(stopped.value)


def test_cancel_during_goal_review_discards_the_ready_reply():
    device, steps, control = Device(), [], ChatControl()
    def review(screen, decision, context, timeout):
        if context["_model_binding"] is GOAL_REVIEW:
            assert device.calls == [(50, 75)] and steps[-1]["status"] == "verifying"
            control.request_stop()
            return goal_review()
        return INPUT_REVIEW
    candidate = check("飞行模式开关显示已启用。", "飞行模式已打开。")
    model = scripted([toggle(candidate)], review)
    with pytest.raises(ChatHalted, match="已停止"):
        run(device, model, PhoneChat("开启飞行模式", [], control, pytest.fail, on_step=steps.append))
    assert not device.held and device.calls == [(50, 75)]
    assert steps[-1]["status"] == "interrupted" and not any(s["status"] == "verified" for s in steps)


def test_changing_foreground_before_dispatch_consumes_the_replan_budget():
    device, steps = AppDevice(), []
    device.foreground_package = Mock(side_effect=["example.one", "example.two"] * 2)
    move = toggle(None)
    model = scripted([move, move], [INPUT_REVIEW, INPUT_REVIEW])
    with pytest.raises(ChatHalted, match="前台应用"):
        run(device, model, PhoneChat("切换开关", [], ChatControl(), pytest.fail, on_step=steps.append), max_replans=1)
    assert model.decide.call_count == 2 and not device.calls
