"""A search can advance across native controls without replanning each input."""
from unittest.mock import Mock

import pytest

from core.schemas import TargetBounds
from phone_agent.control import ChatControl, ChatHalted
from phone_agent.loop import PhoneChat
from phone_agent.search import run_search
from phone_agent.steps import TurnSteps
from test_phone_ui_tree import PKG, button, editor, tree, view


QUERY = "正常穿搭"


class SearchDevice:
    def __init__(self, page="input", *, ime=True, submit=False, value=""):
        self.page, self.value = page, value
        self.ime, self.submit = ime, submit
        self.focused = page == "input"
        self.calls = []
        self.field_id = "search_input"

    def foreground_package(self):
        return PKG

    def read_ui_tree(self):
        if self.page == "home":
            return tree(button("搜索", resource_id=f"{PKG}:id/home_search_icon",
                               **{"class": "android.widget.ImageButton"}))
        if self.page != "input":
            return None
        controls = [editor(self.value, focused=str(self.focused).lower(), clickable="true",
                           resource_id=f"{PKG}:id/{self.field_id}")]
        if self.submit:
            controls.append(button("搜索", bounds="[115,10][215,70]"))
        return tree(*controls)

    def tap_ui_target(self, x, y):
        if self.page == "home":
            self.page = "input"
            self.calls.append("open")
        elif self.focused:
            assert self.submit and (x, y) == (165, 40) and self.value == QUERY
            self.calls.append("button")
            self.page = "results"
        else:
            self.calls.append("focus")
            self.focused = True

    def type_ascii(self, value):
        assert self.value == "" and self.focused
        self.calls.append("text")
        self.value = value

    def has_ime_search(self, package):
        return self.ime and self.focused and package == PKG

    def prepare_ime_search(self, package, query):
        if not self.has_ime_search(package) or self.value != query:
            return None

        def send():
            self.calls.append("ime")
            self.page = "results"
        return send

    def prepare_bound_ime_search(self, package, query, expected_editor):
        read = getattr(self, "read_ime_search_editor", None)
        current = read(package) if callable(read) else self.read_ui_tree()
        if not current or expected_editor not in current.nodes:
            return None
        return self.prepare_ime_search(package, query)


def execute(device, *, on_step=None, context=None, control=None, focused_empty_only=False,
            submit_existing_only=False, expected_field_bounds=None):
    control = control or ChatControl()
    control.wait = Mock()
    chat = PhoneChat("搜索目标词", [], control, pytest.fail)
    updates = []
    steps = TurnSteps(on_step or updates.append)
    steps.begin(2)
    steps.update("reviewing", action="search", title="搜索")
    result = run_search(device, package=PKG, query=QUERY, chat=chat,
                        context={} if context is None else context, steps=steps, remaining=lambda: 30, serial=None,
                        focused_empty_only=focused_empty_only, submit_existing_only=submit_existing_only,
                        expected_field_bounds=expected_field_bounds)
    assert QUERY not in repr(updates)
    return result


def test_go_directly_from_focused_search_field_to_ime_and_wait_for_independent_result():
    device = SearchDevice()
    context = {}
    outcome = execute(device, context=context)
    assert outcome.submitted and outcome.query_entered and outcome.text_dispatched
    assert device.calls == ["text", "ime"]
    assert [row["move"]["action"] for row in context["actions"]] == ["text", "ime_search"]
    assert context["tool_evidence"][0]["action"] == "text"


@pytest.mark.parametrize("initial_button", [None, "[225,10][325,70]"], ids=["appears", "moves"])
def test_submit_button_can_appear_or_move_before_text_is_dispatched(initial_button):
    device = SearchDevice(ime=False, submit=True)
    bounds = initial_button

    def frame():
        nodes = [editor(device.value)]
        if bounds:
            nodes.append(button("搜索", bounds=bounds))
        return tree(*nodes)

    def on_step(step):
        nonlocal bounds
        if step["status"] == "executing" and step.get("operation") == "输入搜索词":
            bounds = "[115,10][215,70]"

    device.read_ui_tree = frame
    assert execute(device, on_step=on_step).submitted
    assert device.calls == ["text", "button"]


def test_disappearing_submit_target_is_not_tapped_after_readback():
    device = SearchDevice(ime=False, submit=True)

    def on_step(step):
        if step["status"] == "executing" and step.get("operation") == "点击搜索按钮":
            device.submit = False

    outcome = execute(device, on_step=on_step)
    assert outcome.query_entered and not outcome.submitted and device.calls == ["text"]


def test_open_focus_type_and_submit_through_one_search():
    device = SearchDevice("home", ime=False, submit=True)
    assert execute(device).submitted
    assert device.calls == ["open", "focus", "text", "button"]


def test_exact_existing_query_is_submitted_without_another_insertion():
    device = SearchDevice(value=QUERY)
    outcome = execute(device)
    assert outcome.submitted and outcome.query_entered and not outcome.text_dispatched
    assert device.calls == ["ime"]


def test_unlabelled_focused_editor_requires_independent_keyboard_search_evidence():
    device = SearchDevice()
    device.field_id = "editor_1"
    assert execute(device).submitted and device.calls == ["text", "ime"]
    other = SearchDevice(ime=False)
    other.field_id = "editor_1"
    assert not execute(other).dispatched and not other.calls


@pytest.mark.parametrize("existing", [True, False])
def test_unknown_submit_control_preserves_known_input_without_sending_enter(existing):
    device = SearchDevice(value=QUERY if existing else "", ime=False)
    outcome = execute(device)
    assert outcome.query_entered and not outcome.submitted
    assert device.calls == ([] if existing else ["text"])


def test_existing_unrelated_text_is_not_appended_to_and_focus_changes_prevent_input():
    device = SearchDevice(value="previous search")
    assert not execute(device).dispatched and not device.calls

    device = SearchDevice()
    def change_focus(step):
        if step.get("operation") == "输入搜索词":
            device.page = "elsewhere"
    assert not execute(device, on_step=change_focus).dispatched and not device.calls


def test_during_query_insertion_tree_loss_returns_a_receipt_without_retyping_or_submitting():
    device = SearchDevice()
    def lose_tree(value):
        device.calls.append("text")
        device.page = "unavailable"
    device.type_ascii = lose_tree
    outcome = execute(device)
    assert outcome.query_entered and outcome.text_dispatched and not outcome.query_present and not outcome.submitted
    assert device.calls == ["text"]


def test_ime_submit_can_use_android_window_text_when_active_hierarchy_hides_it():
    device = SearchDevice()
    app_tree = device.read_ui_tree
    device.read_ui_tree = lambda: tree(editor("", clickable="true"))
    device.read_focused_app_editor = lambda pkg, point: app_tree()
    device.read_ime_search_editor = lambda pkg: app_tree()
    assert execute(device).submitted and device.calls == ["text", "ime"]


def test_stop_after_ime_is_bound_interrupts_submission():
    device = SearchDevice()
    control = ChatControl()
    def prepare(package, query):
        control.request_stop()
        return lambda: pytest.fail("search submitted after stop")
    device.prepare_ime_search = prepare
    with pytest.raises(ChatHalted):
        execute(device, control=control)
    assert device.calls == ["text"]


def test_keyboard_active_window_uses_focused_app_from_the_ime_observation():
    device = SearchDevice(submit=True)
    device.field_id = "obfuscated"
    app_tree = device.read_ui_tree
    device.read_ui_tree = lambda: tree(button("搜索", package="com.example.keyboard"))
    device.read_ime_search_editor = lambda package: app_tree()
    assert execute(device).submitted
    assert device.calls == ["text", "ime"]


def test_anonymous_search_editor_is_bound_by_unique_focus_and_explicit_ime_search():
    device = SearchDevice()
    device.read_ui_tree = lambda: tree(editor(device.value, resource_id=""))
    assert execute(device).submitted and device.calls == ["text", "ime"]


@pytest.mark.parametrize("hint", ["搜索笔记", QUERY])
def test_visible_placeholder_exposed_as_text_can_accept_the_requested_query(hint):
    device = SearchDevice()
    device.read_ui_tree = lambda: tree(editor(device.value or hint, hint=hint,
                                              showing_hint_text=str(not device.value).lower()))
    assert execute(device).submitted
    assert device.calls == ["text", "ime"]


def test_unknown_placeholder_is_not_treated_as_empty_or_as_a_submitted_query():
    device = SearchDevice()
    device.read_ui_tree = lambda: tree(editor(QUERY, hint=QUERY))
    result = execute(device)
    assert result.query_entered and not result.submitted and not device.calls


class PreviousQuery(SearchDevice):
    def __init__(self, clear_label="清除查询文字", clear_id="search_close_btn"):
        super().__init__(value="previous")
        self.clear_label, self.clear_id = clear_label, clear_id
        self.clears_immediately = True

    def read_ui_tree(self):
        bar = view(**{"class": "android.widget.SearchView"}, resource_id="search")
        bar.append(editor(self.value, clickable="true"))
        if self.value:
            bar.append(button(self.clear_label, resource_id=f"{PKG}:id/{self.clear_id}", bounds="[110,10][160,60]"))
        return tree(bar)

    def tap_ui_target(self, x, y):
        assert (x, y) == (135, 35)
        self.calls.append("clear query")
        if self.clears_immediately:
            self.value = ""


def test_clear_only_the_bound_query_before_inserting_its_replacement():
    device = PreviousQuery()
    assert execute(device).submitted
    assert device.calls == ["clear query", "text", "ime"]


def test_no_new_text_when_clear_is_unconfirmed():
    device = PreviousQuery()
    device.clears_immediately = False
    result = execute(device)
    assert result.dispatched and not result.query_entered and not result.submitted
    assert device.calls == ["clear query"]


@pytest.mark.parametrize(("label", "resource"), [
    ("清除搜索历史", "search_close_btn"), ("清除查询文字", "clear_search_history")])
def test_history_buttons_cannot_clear_the_editors_text(label, resource):
    device = PreviousQuery(label, resource)
    assert not execute(device).dispatched and not device.calls


def test_already_visible_query_is_protected_if_focus_cannot_be_confirmed():
    device = SearchDevice(value=QUERY)
    device.focused = False

    def on_step(step):
        if step.get("operation") == "聚焦搜索框":
            device.page = "other"
    result = execute(device, on_step=on_step)
    assert result.query_entered and not result.dispatched and not device.calls


@pytest.mark.parametrize(("page", "focused", "value", "should_submit"), [
    ("home", False, "", False), ("input", False, "", False), ("input", True, QUERY, False),
    ("input", True, "old", False), ("input", True, "", True)])
def test_after_visual_click_only_a_focused_empty_search_editor_can_resume(page, focused, value, should_submit):
    device = SearchDevice(page=page, value=value)
    device.focused = focused
    assert execute(device, focused_empty_only=True).submitted is should_submit
    assert device.calls == (["text", "ime"] if should_submit else [])


@pytest.mark.parametrize(("resource", "description", "text", "valid"), [
    ("search_submit_button", "", "", True), ("search_go_btn", "Submit query", "", True),
    ("icon", "Submit query", "", True), ("chat_send", "Submit query", "", False),
    ("delete", "Submit query", "", False), ("search_close_btn", "搜索", "", False),
    ("search_submit_button", "Submit query", "发送", False)])
def test_search_specific_submit_binding_ignores_unrelated_or_composite_actions(resource, description, text, valid):
    device = SearchDevice(ime=False, submit=True)
    device.read_ui_tree = lambda: tree(editor(device.value), button(text, content_desc=description,
                                       resource_id=f"{PKG}:id/{resource}", bounds="[115,10][215,70]"))
    assert execute(device).submitted is valid
    assert device.calls == (["text", "button"] if valid else ["text"])


@pytest.mark.parametrize("label", ["搜索按钮", "搜尋", "Search button", "SEARCH", None])
def test_native_submit_prefers_the_search_row_over_a_matching_suggestion(label):
    device = SearchDevice(ime=False, submit=True)
    controls = [button("搜索", bounds="[5,150][120,200]")]
    if label:
        owner = button("", bounds="[115,10][215,70]")
        owner.append(view(label, bounds="[120,12][200,65]"))
        controls.append(owner)
    device.read_ui_tree = lambda: tree(editor(device.value), *controls)
    assert execute(device).submitted is bool(label)
    assert device.calls == (["text", "button"] if label else ["text"])


def test_ime_observation_must_agree_with_known_foreground_and_missing_input_channel_is_recoverable():
    device = SearchDevice()
    app_tree = device.read_ui_tree
    device.read_ime_search_editor = lambda package: app_tree()
    device.foreground_package = lambda: "different.application"
    assert not execute(device).dispatched and not device.calls

    device = PreviousQuery()
    device.type_ascii = None
    assert not execute(device).dispatched and not device.calls


def test_unique_focused_search_among_multiple_editors_with_anonymous_or_repeated_ids():
    for field_id in ("", "id_101"):
        device = SearchDevice(submit=True, ime=False)
        device.read_ui_tree = lambda: tree(
            editor("other", resource_id=field_id, focused="false", bounds="[5,80][95,130]"),
            editor(device.value, resource_id=field_id, hint="搜索笔记"),
            button("搜索", bounds="[115,10][215,70]"))
        assert execute(device).submitted and device.calls == ["text", "button"]


def test_system_search_action_can_bind_an_obfuscated_native_field_without_a_visible_ime_key():
    device = SearchDevice(submit=True, ime=False)
    device.field_id = "a1b"
    device.search_editor_active = lambda package: package == PKG
    assert execute(device).submitted and device.calls == ["text", "button"]


def test_focused_native_editor_with_a_comment_label_or_webview_cannot_be_treated_as_search():
    for web in (True, False):
        device = SearchDevice(submit=True)
        device.search_editor_active = lambda package: True
        field = editor(resource_id="", hint="搜索" if web else "写评论")
        if web:
            wrapper = view(**{"class": "android.webkit.WebView"})
            wrapper.append(field)
            field = wrapper
        device.read_ui_tree = lambda: tree(field, button("搜索", bounds="[115,10][215,70]"))
        assert not execute(device).dispatched and not device.calls


def test_search_button_alone_when_system_editor_is_active_does_not_submit_a_suggestion():
    device = SearchDevice(page="home")
    device.search_editor_active = lambda package: True
    outcome = execute(device)
    assert outcome.needs_editor_review and not outcome.dispatched and not device.calls


def test_after_opening_a_slow_first_dump_can_be_followed_by_the_settled_editor(monkeypatch):
    device = SearchDevice(page="home", submit=True, ime=False)
    now = [0.]
    monkeypatch.setattr("phone_agent.changes.monotonic", lambda: now[0])
    reads = []
    original = device.read_ui_tree

    def read():
        if device.page == "input":
            reads.append("input")
            if len(reads) == 1:
                now[0] += 6
                return tree(view("正在进入搜索"))
        return original()
    device.read_ui_tree = read
    outcome = execute(device)
    assert outcome.entry_opened and outcome.submitted and device.calls == ["open", "focus", "text", "button"]


@pytest.mark.parametrize(("page", "value", "focused", "submit"), [
    ("home", "", False, False), ("input", "", True, False), ("input", "unrelated", True, False),
    ("input", QUERY, False, False), ("input", QUERY, True, True)])
def test_resume_after_visual_text_can_only_submit_an_exact_already_focused_query(page, value, focused, submit):
    device = SearchDevice(page=page, value=value)
    device.focused = focused
    outcome = execute(device, submit_existing_only=True)
    assert outcome.submitted == submit and not outcome.text_dispatched and not outcome.entry_opened
    assert device.calls == (["ime"] if submit else [])


def test_exact_visible_hint_is_not_submitted_as_existing_text():
    device = SearchDevice(value=QUERY)
    device.read_ui_tree = lambda: tree(editor(QUERY, hint=QUERY, showing_hint_text="true"))
    assert not execute(device, submit_existing_only=True).dispatched and not device.calls


def test_already_opened_entry_can_bind_a_related_submit_button_to_an_unlabelled_focused_editor():
    device = SearchDevice(value=QUERY, submit=True, ime=False)
    device.read_ui_tree = lambda: tree(editor(device.value, resource_id=""),
                                       button("搜索", bounds="[115,10][215,70]"))
    context = {"actions": [dict(search_entry_package=PKG, move={"action": "tap"}),
                           dict(move={"action": "text", "args": {"text": QUERY}})]}
    outcome = execute(device, submit_existing_only=True, context=context)
    assert outcome.submitted and device.calls == ["button"]


def test_entrance_receipt_after_inconclusive_editor_leaves_followup_to_visual_review():
    device = SearchDevice(page="home")
    read_tree = device.read_ui_tree
    device.read_ui_tree = lambda: read_tree() if device.page == "home" else tree(view("建议"))
    outcome = execute(device)
    assert outcome.entry_opened and not outcome.query_entered and not outcome.submitted
    assert "定位" in outcome.evidence and device.calls == ["open"]


@pytest.mark.parametrize(("label", "resource", "heading", "editor_review"), [
    ("搜索", "nav_button", "", False), ("搜索", "search_go_btn", "", True),
    ("Submit query", "", "", True), ("搜索", "a10", "猜你想搜", True),
    ("搜索", "home_search_icon", "搜索历史", True)])
def test_a_search_label_without_a_bound_editor_is_not_automatically_an_entry(label, resource, heading, editor_review):
    device = SearchDevice(page="home", ime=False)
    device.search_editor_active = lambda _: None
    device.read_ui_tree = lambda: tree(button(label, resource_id=f"{PKG}:id/{resource}"), view(heading))
    outcome = execute(device)
    assert not outcome.entry_opened and not outcome.dispatched and not device.calls
    assert outcome.needs_editor_review is editor_review


@pytest.mark.parametrize("ime", [False, True])
@pytest.mark.parametrize("changed_when", ["never", "before", "at_dispatch"])
def test_resumed_submission_binds_initial_visual_bounds_and_rechecks_the_same_native_editor(ime, changed_when):
    device = SearchDevice(value=QUERY, ime=ime, submit=not ime)
    rect = ["[5,10][105,70]" if changed_when != "before" else "[5,140][105,200]"]

    def frame():
        nodes = [editor(QUERY, bounds=rect[0])]
        if not ime:
            nodes.append(button("搜索", bounds="[115,10][215,70]"))
        return tree(*nodes)
    device.read_ui_tree = frame

    def move_field(step):
        if changed_when == "at_dispatch" and step.get("operation") in {"点击搜索按钮", "使用键盘搜索"}:
            rect[0] = "[5,140][105,200]"
    outcome = execute(device, submit_existing_only=True, on_step=move_field,
                      expected_field_bounds=TargetBounds(left=7, top=13, right=100, bottom=68))
    assert outcome.submitted is (changed_when == "never")
    assert device.calls == (["ime" if ime else "button"] if outcome.submitted else [])


def test_old_unbound_ime_adapter_cannot_submit_after_visual_identification():
    device = SearchDevice(value=QUERY, ime=True)
    device.prepare_bound_ime_search = None
    result = execute(device, submit_existing_only=True,
                     expected_field_bounds=TargetBounds(left=5, top=10, right=105, bottom=70))
    assert not result.submitted and not device.calls


def test_a_small_different_control_inside_the_reviewed_box_does_not_identify_the_editor():
    device = SearchDevice(value=QUERY)
    device.read_ui_tree = lambda: tree(editor(QUERY, bounds="[49,35][61,45]"))
    result = execute(device, submit_existing_only=True,
                     expected_field_bounds=TargetBounds(left=5, top=10, right=105, bottom=70))
    assert not result.submitted and not device.calls


def test_ime_key_from_a_different_editor_showing_the_same_query_is_never_sent():
    device = SearchDevice(value=QUERY)
    prepare = device.prepare_bound_ime_search

    def focus_changes_during_ime_probe(package, query, expected_editor):
        device.field_id = "other_search_input"
        return prepare(package, query, expected_editor)

    device.prepare_bound_ime_search = focus_changes_during_ime_probe
    assert not execute(device).submitted and device.calls == []


@pytest.mark.parametrize("button_submit", [True, False])
def test_native_submission_never_captures_a_preview_only_frame(button_submit):
    from perception.screenshot import ScreenshotError

    device = SearchDevice(submit=button_submit, ime=not button_submit)
    device.screenshot = Mock(side_effect=ScreenshotError("preview unavailable"))
    target = Mock()
    chat = PhoneChat("搜索" + QUERY, [], ChatControl(), pytest.fail, on_target=target)
    steps = TurnSteps()
    steps.begin(1, action="search")
    result = run_search(device, package=PKG, query=QUERY, chat=chat, context={}, steps=steps,
                        remaining=lambda: 30, serial="offline")
    assert result.submitted
    assert device.calls == ["text", "button" if button_submit else "ime"]
    device.screenshot.assert_not_called()
    target.assert_not_called()
