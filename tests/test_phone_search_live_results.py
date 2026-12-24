"""Live/instant search verification when an app shows results without a submit button."""
from unittest.mock import Mock

import pytest

from phone_search_plan import search_plan, skill_review
from phone_agent.control import ChatControl, ChatHalted
from phone_agent.loop import PhoneChat
from phone_agent.search_visual import SEARCH_FORM_REVIEW
from phone_agent.verification import GOAL_REVIEW
from test_phone_chat_runtime import make_decision, run
from test_phone_search_recovery import GOAL, OpaqueSearchPage, QUERY, execute, form_review
from test_phone_ui_tree import editor, tree, view
from test_phone_verification import goal_review


class LiveSearchPhone(OpaqueSearchPage):
    """Focused native search box with no app submit button and no IME search key."""

    def __init__(self, *, native_results: bool = False):
        super().__init__()
        self.page = "input"
        self.focused = True
        self.native_results = native_results

    def read_ui_tree(self):
        field = self.field
        bounds = f"[{field.left},{field.top}][{field.right + 1},{field.bottom + 1}]"
        nodes = [editor(self.value, bounds=bounds)]
        if self.native_results and self.value == QUERY:
            pkg = self.foreground_package()
            results = view(
                "",
                **{"class": "androidx.recyclerview.widget.RecyclerView"},
                resource_id=f"{pkg}:id/search_results",
                bounds="[0,120][360,760]",
            )
            results.append(
                view(
                    f"{QUERY} 精选结果",
                    resource_id=f"{pkg}:id/search_result_item",
                    bounds="[20,140][340,220]",
                    clickable="true",
                )
            )
            nodes.append(results)
        return tree(*nodes)

    def tap(self, x, y):
        pytest.fail("Live search without a submit button should not tap a submit control")


def test_live_search_without_submit_button_verifies_visual_results_and_completes():
    device, steps = LiveSearchPhone(), []
    bindings = []

    def review(screen, candidate, request, timeout):
        binding = request["_model_binding"]
        bindings.append(binding)
        if binding is GOAL_REVIEW:
            assert device.value == QUERY
            return goal_review(reason="已显示原词的实时搜索结果列表。")
        assert binding is SEARCH_FORM_REVIEW and request["submit_only"]
        return form_review(
            device,
            field_bounds=None,
            field_value=None,
            focused_search=False,
            contents="unclear",
            submit_label=None,
            submit_kind=None,
            submit_bounds=None,
        )

    result, _ = execute(device, review, steps)
    assert result["status"] == "completed"
    assert device.calls == ["text"]
    assert bindings == [SEARCH_FORM_REVIEW, GOAL_REVIEW]
    assert steps[-1]["status"] == "verified"
    assert steps[-1]["result_source"] == "visual"


def test_live_search_without_submit_button_stops_when_results_not_shown():
    device, steps = LiveSearchPhone(), []
    bindings = []

    def review(screen, candidate, request, timeout):
        binding = request["_model_binding"]
        bindings.append(binding)
        if binding is GOAL_REVIEW:
            return goal_review("replan", "当前仅显示联想词，未看到结果列表。")
        assert binding is SEARCH_FORM_REVIEW and request["submit_only"]
        return form_review(
            device,
            field_bounds=None,
            field_value=None,
            focused_search=False,
            contents="unclear",
            submit_label=None,
            submit_kind=None,
            submit_bounds=None,
        )

    with pytest.raises(ChatHalted, match="联想词"):
        execute(device, review, steps)
    assert device.calls == ["text"]
    assert bindings == [SEARCH_FORM_REVIEW, GOAL_REVIEW, GOAL_REVIEW]
    assert steps[-1]["status"] == "unverified"


def test_live_search_with_native_results_skips_submit_button_visual_review():
    device, steps = LiveSearchPhone(native_results=True), []
    device.prepare_bound_ime_search = Mock(side_effect=AssertionError("Results are already present"))
    device.read_ui_tree = Mock(wraps=device.read_ui_tree)
    review = Mock(side_effect=AssertionError("Native live results should not require visual review"))

    result, _ = execute(device, review, steps)
    assert result["status"] == "completed"
    assert device.calls == ["text"]
    assert steps[-1]["status"] == "verified"
    assert steps[-1]["result_source"] == "native"
    device.prepare_bound_ime_search.assert_not_called()
    assert device.read_ui_tree.call_count == 3  # locate, pre-paste, readback with results
    review.assert_not_called()


@pytest.mark.parametrize("results_ready", [True, False])
def test_compound_goal_live_search_verifies_results_before_continuing(results_ready):
    device, steps = LiveSearchPhone(), []
    compound_goal = f"启动小红书并搜索“{QUERY}”，然后打开第一篇"
    model = Mock()
    bindings = []
    goal_reviews = 0

    def review(screen, candidate, request, timeout):
        nonlocal goal_reviews
        binding = request["_model_binding"]
        bindings.append(binding)
        if binding is SEARCH_FORM_REVIEW:
            assert request["submit_only"]
            return form_review(
                device,
                field_bounds=None,
                field_value=None,
                focused_search=False,
                contents="unclear",
                submit_label=None,
                submit_kind=None,
                submit_bounds=None,
            )
        if binding is GOAL_REVIEW:
            goal_reviews += 1
            if results_ready:
                return goal_review(reason="已显示实时搜索结果列表。")
            return goal_review("replan", "当前尚未出现搜索结果列表。")
        pytest.fail("技能授权不应调用视觉审查")

    model.review_text.return_value = skill_review()

    model.review.side_effect = review
    model.decide.side_effect = [
        search_plan(QUERY, "小红书", on_success="continue"),
        make_decision(
            "finish",
            "已完成搜索并查看结果。",
            goal_check={
                "success_criteria": "已查看目标搜索结果。",
                "candidate_answer": "已完成搜索并查看结果。",
                "foreground_app": "小红书",
            },
        ),
    ]
    control = ChatControl()
    control.wait = Mock()
    chat = PhoneChat(compound_goal, [], control, pytest.fail, text_input=device.paste, on_step=steps.append)

    if results_ready:
        result = run(device, model, chat)
        assert result["status"] == "completed"
        assert device.calls == ["text"]
        assert SEARCH_FORM_REVIEW in bindings
        assert goal_reviews >= 2
        assert model.decide.call_count == 2
    else:
        with pytest.raises(ChatHalted, match="尚未出现搜索结果列表"):
            run(device, model, chat)
        assert device.calls == ["text"]
        assert SEARCH_FORM_REVIEW in bindings
        assert model.decide.call_count == 1


def test_rejected_submit_button_still_halts_without_live_result_review():
    device, steps = LiveSearchPhone(), []
    bindings = []

    def review(screen, candidate, request, timeout):
        binding = request["_model_binding"]
        bindings.append(binding)
        assert binding is SEARCH_FORM_REVIEW
        return form_review(
            device,
            field_bounds=None,
            field_value=None,
            focused_search=False,
            contents="unclear",
            submit_label="发送",
            submit_kind="app_button",
        )

    with pytest.raises(ChatHalted, match="提交按钮"):
        execute(device, review, steps)
    assert device.calls == ["text"]
    assert bindings == [SEARCH_FORM_REVIEW]
