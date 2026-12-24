"""Replay the opened search page whose Android hierarchy never exposed its input field."""
import json
from unittest.mock import Mock

import pytest
from PIL import ImageDraw

from core.schemas import TargetBounds
from models.base import Reply
from phone_search_plan import search_turn
from phone_agent.control import ChatControl, ChatHalted
from phone_agent.loop import PhoneChat
from phone_agent.search_visual import SEARCH_FOCUS_REVIEW, SEARCH_FORM_REVIEW
from phone_agent.verification import GOAL_REVIEW
from test_phone_chat_runtime import guard_verdict, run
from test_phone_search_frames import scene, snapshot
from test_phone_search_loop import SearchPhone
from test_phone_ui_tree import editor, tree, view
from test_phone_verification import goal_review


QUERY = "海边正常穿搭"
GOAL = f"打开小红书，搜索{QUERY}。"


class OpaqueSearchPage(SearchPhone):
    def __init__(self):
        super().__init__(page="home", ime=False)
        self.caret = False
        self.surface, self.field, self.submit_box = scene()

    def read_ui_tree(self):
        if self.page == "home":
            return super().read_ui_tree()
        # The native search entry was found, but neither the field nor the
        # keyboard action is exposed after it opens.
        return tree(view("历史记录"))

    def tap_ui_target(self, x, y):
        super().tap_ui_target(x, y)
        self.focused = True

    def screenshot(self):
        self.caret = not self.caret
        image = self.surface.copy()
        draw = ImageDraw.Draw(image)
        draw.text((33, 50), "query" if self.value else "suggestion", fill="black" if self.value else "gray")
        if self.caret:
            draw.rectangle((26, 50, 27, 70), fill="#297ace")
        return snapshot(image)

    def tap(self, x, y):
        assert self.held and self.value == QUERY
        assert self.submit_box.left <= x <= self.submit_box.right
        assert self.submit_box.top <= y <= self.submit_box.bottom
        self.calls.append("submit")
        self.page = "results"


def form_review(device, *, before_input=False, **changes):
    fields = dict(focused_search=True, contents="entered_text" if device.value else "placeholder",
                  field_value=device.value or None, field_bounds=device.field.model_dump(),
                  keyboard_bounds=None)
    if not before_input:
        fields.update(submit_label="搜索", submit_kind="app_button", submit_bounds=device.submit_box.model_dump())
    data = json.loads(guard_verdict(False, "已见唯一搜索框和带搜索动作的键盘。").raw)
    return Reply(json.dumps({**data, **fields, **changes}), 0, {})


def execute(device, review, steps, control=None):
    model = Mock()
    model.decide.side_effect = AssertionError("unexpected per-action replanning")
    model.review.side_effect = review
    control = control or ChatControl()
    control.wait = Mock()
    turn = search_turn(device, model, model, query=QUERY, app_name="小红书")
    result = run(device, turn, PhoneChat(GOAL, [], control, pytest.fail, text_input=device.paste, on_step=steps.append))
    return result, model


def test_entry_then_opaque_editor_blink_readback_and_submit_without_four_text_plans():
    device, steps = OpaqueSearchPage(), []

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            assert device.page == "results"
            return goal_review(reason="已显示本次查询的结果列表。")
        assert QUERY not in repr(request) and QUERY not in repr(candidate)
        assert request["before_input"] == (not device.value)
        reply = form_review(device, before_input=request["before_input"])
        if request["before_input"]:
            assert {"submit_label", "submit_kind", "submit_bounds"}.isdisjoint(json.loads(reply.raw))
        return reply

    result, model = execute(device, review, steps)
    assert result["status"] == "completed" and device.calls == ["open", "text", "submit"]
    assert [call.args[2]["_model_binding"] for call in model.review.call_args_list] == [
        SEARCH_FOCUS_REVIEW, SEARCH_FORM_REVIEW, GOAL_REVIEW]
    assert {s["number"]: s["action"] for s in steps} == {1: "launch_app", 2: "search"}
    assert steps[-1]["status"] == "verified" and QUERY not in repr(steps)


@pytest.mark.parametrize("condition", ["old_text", "focus", "unsafe", "wrong_readback", "send_key"])
def test_inconclusive_focus_or_value_never_submits_or_replays_input(condition):
    device, steps = OpaqueSearchPage(), []

    def review(screen, candidate, request, timeout):
        before_input = request["before_input"]
        assert request["_model_binding"] is (SEARCH_FOCUS_REVIEW if before_input else SEARCH_FORM_REVIEW)
        fields = {}
        if condition == "old_text":
            fields = dict(contents="entered_text", field_value="其他内容")
        elif condition == "focus":
            fields = dict(focused_search=False)
        elif condition == "unsafe":
            fields = dict(screen_safe=False)
        elif device.value and condition == "wrong_readback":
            fields = dict(field_value=QUERY + "推荐")
        elif device.value and condition == "send_key":
            fields = dict(submit_label="发送")
        return form_review(device, before_input=before_input, **fields)

    with pytest.raises(ChatHalted):
        execute(device, review, steps)
    assert device.calls == (["open", "text"] if condition in {"wrong_readback", "send_key"} else ["open"])
    assert steps[-1]["status"] == "unverified" and not device.held


def test_stop_during_visual_readback_releases_input_without_submitting():
    device, steps, control = OpaqueSearchPage(), [], ChatControl()

    def review(screen, candidate, request, timeout):
        if device.value:
            control.request_stop()
        return form_review(device, before_input=request["before_input"])

    with pytest.raises(ChatHalted, match="已停止"):
        execute(device, review, steps, control)
    assert device.calls == ["open", "text"] and steps[-1]["status"] == "interrupted"


@pytest.mark.parametrize(("native_input", "native_readback"), [(False, False), (True, True), (True, False), (False, True)])
@pytest.mark.parametrize("changed", ["window", "connection", "unchanged"])
def test_submit_stays_bound_to_the_recipient_of_the_query(native_input, native_readback, changed):
    device, steps = OpaqueSearchPage(), []
    device.ime = True

    def window(package):
        if device.page == "input" and native_input and native_readback and changed != "window":
            pytest.fail("A stable native connection needs no window lookup")
        return b"new" if device.value and changed == "window" else b"original"

    def identity(package):
        # Some keyboards expose no connection ID. The window is their fallback.
        connection = None if changed == "window" else b"original"
        if device.value and changed == "connection":
            connection = b"new"
        return "search", None, connection

    device.foreground_window = window
    device.search_editor_snapshot = identity
    opaque_tree = device.read_ui_tree
    field = device.field
    bounds = f"[{field.left},{field.top}][{field.right + 1},{field.bottom + 1}]"

    def read_tree():
        if device.page == "input" and (native_readback if device.value else native_input):
            return tree(editor(device.value, bounds=bounds))
        return opaque_tree()

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            return goal_review()
        return form_review(device, before_input=request["before_input"])

    device.read_ui_tree = read_tree
    if changed == "unchanged":
        assert execute(device, review, steps)[0]["status"] == "completed"
        assert device.calls == ["open", "text", "ime" if native_readback else "submit"]
        return
    with pytest.raises(ChatHalted, match="窗口|接收框"):
        execute(device, review, steps)
    assert device.calls == ["open", "text"] and not device.held
    assert steps[-1]["status"] == "unverified"


@pytest.mark.parametrize(("readback", "moved"), [(QUERY, False), (None, False), (QUERY, True)])
def test_native_paste_then_opaque_editor_reuses_the_input_receipt(readback, moved):
    device, steps = OpaqueSearchPage(), []
    device.page, device.focused = "input", True
    field = device.field.model_copy(update={"top": 140, "bottom": 181}) if moved else device.field
    bounds = f"[{field.left},{field.top}][{field.right + 1},{field.bottom + 1}]"
    device.read_ui_tree = lambda: tree(view("历史记录")) if device.value else tree(editor(bounds=bounds))

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            return goal_review(reason="已显示原词的结果。")
        assert request["_model_binding"] is SEARCH_FORM_REVIEW and device.value == QUERY
        return form_review(device, contents="entered_text" if readback else "empty", field_value=readback)

    if readback and not moved:
        result, model = execute(device, review, steps)
        assert result["status"] == "completed" and model.review.call_count == 2
        assert device.calls == ["text", "submit"]
    else:
        with pytest.raises(ChatHalted, match="同一搜索框" if moved else "完整原词"):
            execute(device, review, steps)
        assert device.calls == ["text"] and steps[-1]["status"] == "unverified"


def test_ordinary_editor_with_done_key_can_use_the_apps_search_button():
    device, steps = OpaqueSearchPage(), []
    device.search_editor_state = lambda package: "text"

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            return goal_review(reason="查询结果已出现。")
        assert request["system_search_editor"] == "text"
        return form_review(device, before_input=request["before_input"])

    assert execute(device, review, steps)[0]["status"] == "completed"
    assert device.calls == ["open", "text", "submit"]


@pytest.mark.parametrize("ime_state", ["search", "text"])
def test_visual_keyboard_search_key_with_normalized_model_coordinates(ime_state):
    device, steps = OpaqueSearchPage(), []
    device.search_editor_state = lambda package: ime_state
    keyboard = TargetBounds(left=0, top=480, right=359, bottom=759)
    key = TargetBounds(left=278, top=679, right=349, bottom=735)
    draw = ImageDraw.Draw(device.surface)
    draw.rectangle(tuple(device.submit_box.model_dump().values()), fill="white")
    draw.rectangle(tuple(key.model_dump().values()), fill="#158564")
    device.submit_box = key

    def normalized(box):
        return {name: round(1000 * value / (359 if name in {"left", "right"} else 759))
                for name, value in box.model_dump().items()}

    def review(screen, candidate, request, timeout):
        if request["_model_binding"] is GOAL_REVIEW:
            return goal_review(reason="已显示查询结果。")
        before_input = request["before_input"]
        submit = {} if before_input else dict(submit_kind="ime_search", submit_bounds=normalized(key))
        reply = form_review(device, before_input=before_input, field_bounds=normalized(device.field),
                            keyboard_bounds=normalized(keyboard), **submit)
        reply.coordinate_space = "normalized_1000"
        return reply

    if ime_state == "search":
        assert execute(device, review, steps)[0]["status"] == "completed"
        assert device.calls == ["open", "text", "submit"]
    else:
        with pytest.raises(ChatHalted, match="提交按钮"):
            execute(device, review, steps)
        assert device.calls == ["open", "text"]


def test_focus_conflict_arriving_during_form_review_blocks_paste():
    device, steps = OpaqueSearchPage(), []
    state = {"current": None}
    device.search_editor_state = lambda package: state["current"]

    def review(screen, candidate, request, timeout):
        state["current"] = "blocked"
        return form_review(device, before_input=request["before_input"])

    with pytest.raises(ChatHalted, match="系统编辑器"):
        execute(device, review, steps)
    assert device.calls == ["open"]


def test_search_label_in_the_suggestions_list_cannot_be_used_as_a_submit_button():
    device, steps = OpaqueSearchPage(), []

    def review(screen, candidate, request, timeout):
        if request["before_input"]:
            return form_review(device, before_input=True)
        return form_review(device, submit_bounds=dict(left=40, top=160, right=110, bottom=190))

    with pytest.raises(ChatHalted, match="提交按钮"):
        execute(device, review, steps)
    assert device.calls == ["open", "text"]
