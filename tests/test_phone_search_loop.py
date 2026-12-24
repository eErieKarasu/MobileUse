"""Exercise search batching, result verification and visual fallback via run_tasks."""
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from phone_search_plan import search_plan, search_turn, skill_review
from phone_agent.control import ChatControl, ChatHalted
from phone_agent.loop import PhoneChat
from phone_agent.verification import GOAL_REVIEW
from core.settings import Settings
from tasks.runner import run_tasks
from test_phone_app_open import APP, AppDevice
from test_phone_chat_runtime import guard_verdict, make_decision, run
from test_phone_search import PKG, QUERY, SearchDevice
from test_phone_ui_tree import button, editor, tree, view
from test_phone_verification import goal_review


class SearchPhone(AppDevice, SearchDevice):
    def __init__(self, *, current=PKG, **options):
        AppDevice.__init__(self, resolved=PKG, initial=current, opened=PKG)
        SearchDevice.__init__(self, **options)

    def paste(self, serial, value):
        assert self.held and self.focused and serial == self.adb.serial
        self.calls.append("text")
        self.value += value
        return True

    def type_ascii(self, value):
        assert value.isascii(), "Unicode search must use the mirror text channel"
        super().type_ascii(value)


def execute(device, goal, model, steps, *, query=QUERY):
    turn = search_turn(device, model, model, query=query, app_name=APP if APP in goal else None)
    return run(device, turn, PhoneChat(goal, [], ChatControl(), pytest.fail, text_input=device.paste,
                                        on_step=steps.append))


def test_open_search_and_verify_results_without_planning_each_command():
    device, model, steps = SearchPhone(current="example.launcher"), Mock(), []

    def results(screen, candidate, context, timeout):
        assert device.page == "results" and device.held
        assert context["_model_binding"] is GOAL_REVIEW and context["expected_foreground_package"] == PKG
        assert QUERY in context["goal"] and "联想" in context["goal_check"]["success_criteria"]
        return goal_review(reason="原词和结果列表均可见。")

    model.review.side_effect = results
    result = execute(device, f"打开{APP}，搜索“{QUERY}”", model, steps)
    assert result["status"] == "completed" and not device.held
    assert device.calls == [("launch", PKG), "text", "ime"]
    model.decide.assert_not_called()
    model.review.assert_called_once()
    assert {s["number"]: s["action"] for s in steps} == {1: "launch_app", 2: "search"}
    assert steps[-1]["status"] == "verified" and QUERY not in repr(steps)


def test_one_subscription_covers_entry_focus_delayed_paste_and_result_page_without_images():
    device = SearchPhone(page="home", submit=True, ime=False)
    signal, planner = Mock(), Mock()
    operations, waits = [], []
    active = False
    pending = None
    results_ready = False
    original_tree = device.read_ui_tree

    @contextmanager
    def watch():
        nonlocal active
        assert not active
        active = True
        try:
            yield signal
        finally:
            active = False

    def send(operation):
        nonlocal pending
        assert active and pending is None
        operations.append(operation)
        pending = operation
        return True

    def on_hint(_timeout):
        nonlocal pending, results_ready
        assert active and pending
        waits.append(pending)
        # The first notifications arrive before the app publishes its new state.
        if waits.count(pending) == 3:
            if pending == "open":
                device.page = "input"
            elif pending == "focus":
                device.focused = True
            elif pending == "paste":
                device.value = QUERY
            else:
                results_ready = True
            pending = None
        return True

    def read_tree():
        if results_ready:
            listing = view(content_desc="搜索结果", **{"class": "android.widget.ListView"})
            listing.append(button("笔记", resource_id=PKG + ":id/search_result_item"))
            return tree(editor(QUERY), listing)
        return original_tree()

    def tap(x, y):
        if device.page == "home":
            return send("open")
        return send("submit" if device.focused else "focus")

    signal.wait.side_effect = on_hint
    device.watch_ui_events, device.read_ui_tree, device.tap_ui_target = watch, read_tree, tap
    device.screenshot = Mock(side_effect=AssertionError("Native state was available"))
    chat = PhoneChat(f"搜索“{QUERY}”", [], ChatControl(), pytest.fail, on_step=lambda step: None,
                     prepare_search_replacement=lambda _: lambda query: send("paste"))
    turn = search_turn(device, planner, planner, query=QUERY)
    result, = run_tasks(device, turn, turn, Settings(), phone_chat=chat)
    assert result["status"] == "completed" and not active
    assert operations == ["open", "focus", "paste", "submit"]
    assert waits == [operation for operation in operations for _ in range(3)]
    planner.review.assert_not_called()


@pytest.mark.parametrize("state", ["results", "empty", "suggestions", "wrong query", "loading", "retry button"])
def test_submitted_search_uses_native_result_list_when_the_app_labels_it(state):
    device, model, steps = SearchPhone(), Mock(), []
    normal_tree = device.read_ui_tree

    def read_tree():
        if device.page != "results":
            return normal_tree()
        listing = view(content_desc="搜索建议" if state == "suggestions" else "搜索结果",
                       **{"class": "android.widget.ListView"})
        if state == "empty":
            listing.append(view("暂无搜索结果"))
        elif state == "retry button":
            listing.append(button("重试"))
        elif state != "loading":
            listing.append(button("海边搭配笔记", resource_id=PKG + ":id/search_result_item"))
        return tree(editor("其他词" if state == "wrong query" else QUERY), listing)

    device.read_ui_tree = read_tree
    model.review.return_value = goal_review("replan", "页面仍未确认。")
    if state in {"results", "empty"}:
        assert execute(device, f"搜索“{QUERY}”", model, steps)["status"] == "completed"
        model.review.assert_not_called()
        assert ("空结果页" if state == "empty" else "结果列表") in steps[-1]["evidence"]
    else:
        with pytest.raises(ChatHalted, match="页面仍未确认"):
            execute(device, f"搜索“{QUERY}”", model, steps)
        assert model.review.called
    assert device.calls == ["text", "ime"]


def test_submit_receipt_and_suggestions_cannot_complete_or_replay_a_search():
    device, model, steps = SearchPhone(value=QUERY), Mock(), []
    model.review.return_value = goal_review("replan", "仅出现联想词，尚未看到结果。")
    with pytest.raises(ChatHalted, match="联想词"):
        execute(device, f"搜索“{QUERY}”", model, steps)
    assert device.calls == ["ime"] and steps[-1]["status"] == "unverified"
    assert steps[-1]["search_input"] == "existing"
    model.decide.assert_not_called()
    assert model.review.call_count == 2


def test_first_frame_after_submission_can_still_be_the_suggestions_window():
    device, model, steps = SearchPhone(), Mock(), []
    model.review.side_effect = [goal_review("replan", "还在显示联想词。"), goal_review(reason="已显示搜索结果。")]
    assert execute(device, f"搜索“{QUERY}”", model, steps)["status"] == "completed"
    assert device.calls == ["text", "ime"] and {s["number"] for s in steps} == {1}
    model.decide.assert_not_called()


def test_visual_search_entry_hands_a_focused_editor_back_to_the_batch():
    device, model, steps = SearchPhone(page="custom"), Mock(), []

    def open_editor(x, y):
        assert device.held
        device.calls.append("visual tap")
        device.page, device.focused = "input", True

    device.tap = open_editor
    model.decide.return_value = make_decision("tap", "点击搜索入口", {"x": 500, "y": 500})
    model.review.side_effect = [goal_review(reason="结果列表可见。")]
    assert execute(device, f"搜索“{QUERY}”", model, steps)["status"] == "completed"
    assert device.calls == ["visual tap", "text", "ime"]
    model.decide.assert_called_once()
    assert steps[-1]["action"] == "search" and steps[-1]["status"] == "verified"


def test_foreground_changes_after_entry_stop_before_another_plan_or_input():
    device, model, steps = SearchPhone(page="custom"), Mock(), []

    def open_other_window(x, y):
        assert device.held
        device.calls.append("entry")
        device.foreground = "other.app"

    device.tap = open_other_window
    model.decide.return_value = make_decision("tap", "激活搜索框", {"x": 500, "y": 500})
    model.review.return_value = guard_verdict(False, "搜索入口可见。")
    with pytest.raises(ChatHalted, match="前台"):
        execute(device, f"搜索“{QUERY}”", model, steps)
    assert device.calls == ["entry"] and not device.held
    assert steps[-1]["action"] == "search" and steps[-1]["status"] == "unverified"
    model.decide.assert_called_once()
    model.review.assert_not_called()


@pytest.mark.parametrize("foreground", [None, "other.app"])
@pytest.mark.parametrize("purpose", [None, "search_entry"])
def test_entry_candidate_requires_its_bound_app_even_on_replanning(foreground, purpose):
    device, model, steps = SearchPhone(page="custom"), Mock(), []
    model.decide.return_value = make_decision("tap", "激活搜索入口。", {"x": 500, "y": 500}, tap_purpose=purpose)

    def on_step(step):
        steps.append(step)
        if step["action"] == "search" and step["status"] == "skipped":
            device.foreground = foreground

    chat = PhoneChat(f"打开{APP}，搜索{QUERY}", [], ChatControl(), pytest.fail, on_step=on_step)
    with pytest.raises(ChatHalted, match="未确认搜索入口属于目标应用"):
        run(device, search_turn(device, model, model, query=QUERY, app_name=APP), chat, max_replans=0)
    assert not device.calls and not device.held
    assert steps[-1]["action"] == "tap" and steps[-1]["status"] == "skipped"
    model.review.assert_not_called()


@pytest.mark.parametrize("proposals", [
    ("foreground", "usable_page", "foreground"),
    ("foreground", "wait", "foreground"),
    ("wait", "wait", "wait"),
])
def test_search_locator_bounds_rounds_without_progress(proposals):
    device, model, steps = SearchPhone(page="custom"), Mock(), []
    stages = []

    def plan(screen, context, timeout):
        stages.append(context["stage"])
        proposal = proposals[len(stages) - 1]
        if proposal == "wait":
            return make_decision("wait", "等待页面。", {"seconds": .001})
        return make_decision("launch_app", "核对前台应用。", {"app_name": APP, "verification": proposal})

    model.decide.side_effect = plan
    model.review.return_value = guard_verdict(False, "页面仍在加载。")
    chat = PhoneChat(f"打开{APP}，搜索“{QUERY}”", [], ChatControl(), pytest.fail, on_step=steps.append)
    with pytest.raises(ChatHalted, match="搜索入口.*停止重试"):
        run(device, search_turn(device, model, model, query=QUERY, app_name=APP), chat, max_replans=2)

    assert stages == ["locate_search_entry"] * 3
    assert not device.calls and not device.held
    model.review.assert_not_called()
    final = {step["number"]: step["status"] for step in steps}
    assert final.pop(1) == "verified"
    assert list(final.values()) == ["executed" if proposal == "wait" else "skipped" for proposal in proposals]


def test_search_locator_can_launch_after_the_foreground_really_changes():
    device, model, steps = SearchPhone(page="custom"), Mock(), []
    launch = device.launch_app

    def activate(package):
        launch(package)
        device.page, device.focused = "input", True

    def on_step(step):
        steps.append(step)
        if step["action"] == "launch_app" and step["status"] == "skipped":
            device.foreground = "other.app"

    device.launch_app = activate
    model.decide.return_value = make_decision("launch_app", "打开指定应用。", {"app_name": APP})
    model.review.side_effect = [guard_verdict(False, "允许打开指定应用。"), goal_review(reason="结果页已显示。")]
    chat = PhoneChat(f"打开{APP}，搜索“{QUERY}”", [], ChatControl(), pytest.fail,
                     text_input=device.paste, on_step=on_step)
    assert run(device, search_turn(device, model, model, query=QUERY, app_name=APP), chat, max_replans=1)["status"] == "completed"
    assert device.calls == [("launch", PKG), "text", "ime"] and not device.held
    assert model.decide.call_count == model.review.call_count == 2
    assert steps[-1]["action"] == "search" and steps[-1]["status"] == "verified"


def test_planner_can_delegate_search_then_answer_the_rest_of_the_goal():
    device, model, steps = SearchPhone(), Mock(), []
    goal = f"请在这里查找“{QUERY}”，告诉我第一个结果的标题"
    model.decide.side_effect = [
        search_plan(QUERY, on_success="continue"),
        make_decision("finish", "标题为周末穿搭。", goal_check=dict(
            candidate_answer="标题为周末穿搭。", success_criteria="原词的结果列表首项标题为周末穿搭。")),
    ]
    model.review_text.return_value = skill_review()
    model.review.side_effect = [goal_review(reason="已见结果列表。"), goal_review(reason="已见首项标题。")]
    result = run(device, model, PhoneChat(goal, [], ChatControl(), pytest.fail, text_input=device.paste, on_step=steps.append))
    assert result == {"status": "completed", "reason": "标题为周末穿搭。"}
    assert device.calls == ["text", "ime"] and model.decide.call_count == 2
    assert [s["action"] for s in steps if s["status"] == "verified"] == ["search", "finish"]


def test_visual_planner_cannot_invent_a_query_from_the_screen():
    device, model, steps = SearchPhone(), Mock(), []
    model.decide.side_effect = [search_plan(QUERY),
                                make_decision("stop", "已停止。")]
    assert run(device, model, PhoneChat("查看当前页面", [], ChatControl(), pytest.fail, on_step=steps.append))["status"] == "stopped"
    assert not device.calls
    model.review.assert_not_called()
