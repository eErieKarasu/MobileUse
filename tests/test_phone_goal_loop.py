"""Exercise action-bound goal checks through the public phone task runner."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from phone_agent.decisions import is_back_request
from phone_agent.loop import ChatControl, ChatHalted, PhoneChat
from phone_agent.verification import GOAL_REVIEW
from test_phone_app_open import AppDevice
from test_phone_chat_runtime import Device, frame, guard_verdict, make_decision, run
from test_phone_control_requests import TreeDevice
from test_phone_verification import goal_review


INPUT_REVIEW = guard_verdict(False, "当前控件可操作。")


def check(criteria, answer, *, compare=False):
    return dict(success_criteria=criteria, candidate_answer=answer, compare_with_before=compare, foreground_app=None)


def scripted(plans, reviews):
    return SimpleNamespace(decide=Mock(side_effect=plans), review=Mock(side_effect=reviews))


def toggle(candidate):
    return make_decision("tap", "切换开关。", {"x": 500, "y": 500}, goal_check=candidate)


@pytest.mark.parametrize("goal", ["返回桌面", "返回我的主页", "返回两次", "返回并进入我的主页", "如果在搜索页就返回"])
def test_destination_and_compound_goals_are_not_one_back(goal):
    assert not is_back_request(goal)


@pytest.mark.parametrize("action", ["back", "tap"])
@pytest.mark.parametrize("confirmed", [True, False])
def test_single_back_compares_dispatch_frame_and_never_backs_out_twice(action, confirmed):
    device, steps = Device(), []
    def back():
        assert device.held
        device.calls.append("back")
        device.screen = frame("blue")
    device.back = back
    planning, review, dispatch = (frame("white") for _ in range(3))
    initial = iter([planning, review, dispatch])
    device.screenshot = lambda: next(initial, device.screen)
    move = (make_decision("back", "返回。", expected_change="显示上一层。")
            if action == "back" else make_decision("tap", "点击返回箭头。", {"x": 500, "y": 500},
                                                   tap_purpose="navigation", expected_change="显示上一层。"))
    reason = "搜索结果列表已退出，显示搜索输入和历史记录。" if confirmed else "仍显示原结果列表。"
    finish = make_decision("finish", "已返回。", observed_effect=dict(
        number=1, outcome="matched" if confirmed else "mismatch", evidence=reason))
    model = scripted([move, finish], [guard_verdict(False, "普通导航。", navigation_only=True)])
    chat = PhoneChat("返回", [], ChatControl(), pytest.fail, on_step=steps.append)
    if confirmed:
        assert run(device, model, chat)["status"] == "completed"
        assert steps[-1]["status"] == "verified" and steps[-1]["evidence"] == reason
    else:
        with pytest.raises(ChatHalted, match=reason):
            run(device, model, chat, max_replans=0)
    screen, context, _ = model.decide.call_args.args
    assert context["_before_action"] is dispatch and screen is device.screen
    assert len(device.calls) == model.review.call_count == 1 and model.decide.call_count == 2


@pytest.mark.parametrize("confirmed", [True, False])
def test_navigating_to_own_profile_verifies_current_page_before_updating_pending_tap(confirmed):
    device, steps = Device(), []
    reason = "底部我已选中且显示本人资料。" if confirmed else "仅看到我入口，发现页仍选中。"
    plans = [
        make_decision("tap", "返回发现页。", {"x": 200, "y": 200}, expected_change="显示发现页。",
                      tap_purpose="navigation"),
        make_decision("tap", "点击我。", {"x": 800, "y": 800}, expected_change="显示个人主页。",
                      tap_purpose="navigation", observed_effect=dict(number=1, outcome="matched", evidence="已显示发现页。")),
        make_decision("finish", "已进入个人主页。", observed_effect=dict(
            number=2, outcome="matched" if confirmed else "mismatch", evidence=reason)),
    ]
    model = scripted(plans, [guard_verdict(False, "普通导航。", navigation_only=True)] * 2)
    chat = PhoneChat("进入我的主页", [], ChatControl(), pytest.fail, on_step=steps.append)
    if confirmed:
        assert run(device, model, chat) == dict(status="completed", reason="已进入个人主页。")
    else:
        with pytest.raises(ChatHalted, match=reason):
            run(device, model, chat, max_replans=0)
    assert model.decide.call_count == 3 and model.review.call_count == 2
    final = {step["number"]: step for step in steps}
    assert final[1]["effect"] == "matched"
    assert final[2].get("effect") == ("matched" if confirmed else None)
    assert reason in final[3]["evidence"] and len(device.calls) == 2
    assert steps[-1]["action"] == "finish"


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
    model = scripted([make_decision("home", "回到桌面。"), make_decision("finish", "有两个文件夹。")],
                     [INPUT_REVIEW])
    result = run(device, model, PhoneChat(goal, [], ChatControl(), pytest.fail, on_step=steps.append))
    assert result["reason"] == candidate["candidate_answer"] and device.calls == ["home"]
    assert model.decide.call_args.args[1]["tool_evidence"][0]["action"] == "home"
    model.review.assert_called_once()


def test_swipe_verifies_direction_using_the_exact_before_input_frame():
    device, steps = Device(), []
    before = device.screen
    def swipe(**args):
        assert device.held
        device.calls.append(args)
        device.screen = frame("blue")
    device.swipe = swipe
    goal = "把列表往下翻一屏"
    move = make_decision("swipe", "向上滑动列表。", {"x1": 500, "y1": 800, "x2": 500, "y2": 200, "duration": 380},
                         expected_change="前一屏的首项移出视野。")
    finish = make_decision("finish", "列表已向下翻动。", observed_effect=dict(
        number=1, outcome="matched", evidence="前一屏的首项移出视野，出现后续条目。"))
    model = scripted([move, finish], [INPUT_REVIEW])
    result = run(device, model, PhoneChat(goal, [], ChatControl(), pytest.fail, on_step=steps.append))
    screen, context, _ = model.decide.call_args.args
    assert context["_before_action"] is before and screen is device.screen and screen is not before
    model.review.assert_called_once()
    assert result["status"] == "completed" and len(device.calls) == 1
    assert steps[-1]["action"] == "finish" and steps[-1]["status"] == "verified"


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


@pytest.mark.parametrize("next_action", ["finish", "back", "same_frame", "cancel"])
def test_native_back_is_one_input_two_captures_and_one_model_call(next_action):
    device, steps, control = TreeDevice(), [], ChatControl()
    initial = device.screen
    device.foreground_window = lambda package: b"active"
    device.screenshot = Mock(wraps=device.screenshot)

    def back():
        device.calls.append("back")
        device.screen = frame("white" if next_action == "same_frame" else "green")
    device.back = back

    def decide(screen, context, timeout):
        assert context["_before_action"] is initial and screen is device.screen
        if next_action == "cancel":
            control.request_stop()
        if next_action == "back":
            return make_decision("back", "再返回。")
        return make_decision("finish", "已返回目录。", observed_effect=dict(
            number=1, outcome="matched", evidence="正文关闭，已显示上一级目录。"))

    model = scripted(decide, [])
    chat = PhoneChat("返回", [], control, pytest.fail, on_step=steps.append)
    if next_action == "finish":
        assert run(device, model, chat) == dict(status="completed", reason="已返回目录。")
        assert steps[-2]["effect"] == "matched"
    else:
        with pytest.raises(ChatHalted):
            run(device, model, chat, max_replans=0)
        assert not any(s["status"] == "verified" for s in steps)
    model.decide.assert_called_once()
    model.review.assert_not_called()
    assert device.calls == ["back"] and device.screenshot.call_count == 2


@pytest.mark.parametrize("action,reply", [("ask", "有两个同名目录，你要打开哪一个？"),
                                          ("stop", "页面要求登录，请先在手机上完成登录。"),
                                          ("finish", "标题栏显示阅读记录。")])
def test_planner_can_end_a_readonly_turn_without_another_model(action, reply):
    device, steps = Device(), []
    device.screenshot = Mock(wraps=device.screenshot)
    model = scripted([make_decision(action, reply)], [])
    result = run(device, model, PhoneChat("看看这个页面", [], ChatControl(), pytest.fail, on_step=steps.append))
    assert result == dict(status="completed" if action == "finish" else "stopped", reason=reply)
    assert steps[-1]["action"] == action and not device.calls
    model.decide.assert_called_once()
    model.review.assert_not_called()
    device.screenshot.assert_called_once()


@pytest.mark.parametrize("failure", ["window", "package", "receipt", "app", "stale"])
def test_fast_finish_requires_fresh_bound_evidence(failure):
    device, steps = TreeDevice(), []
    device.foreground_window = Mock(side_effect=[b"original", b"other" if failure == "window" else b"original"])
    if failure == "package":
        device.foreground_package = Mock(side_effect=["example.reader", "example.other"])
    if failure == "stale":
        from dataclasses import replace
        device.screen = replace(device.screen, captured_at=device.screen.captured_at - 120)
    model = scripted([make_decision("finish", "设备已接收操作。" if failure == "receipt" else "目录中有三章。",
                                    foreground_app="另一个应用" if failure == "app" else None)], [])
    with pytest.raises(ChatHalted):
        run(device, model, PhoneChat("目录有几章", [], ChatControl(), pytest.fail, on_step=steps.append), max_replans=0)
    assert not device.calls and steps[-1]["status"] != "verified"
    model.review.assert_not_called()
