from dataclasses import replace
from unittest.mock import Mock

import pytest

from models.base import ModelError, Reply
from phone_agent.control import ChatHalted
from phone_agent.search_visual import form_current, inspect_form
from core.settings import Limits
from test_phone_search_recovery import OpaqueSearchPage, form_review
from test_phone_search import PKG


@pytest.mark.parametrize("single_window", ["unavailable", "keyboard"])
def test_visual_focus_reads_app_window_alongside_an_anonymous_keyboard(single_window):
    from phone_agent.search_visual import _native_focus
    from test_mobile_ime_search import KEYBOARD, PACKAGE, QUERY, device as runtime_for, snapshot
    from test_phone_ui_tree import tree, view

    runtime = runtime_for(snapshot(key_class="android.view.View", key_id="", label=""))
    single = None if single_window == "unavailable" else tree(view(package=KEYBOARD))
    runtime.read_ui_tree = lambda: single
    field = _native_focus(runtime, PACKAGE, lambda: 30)
    assert field.focused and field.package == PACKAGE and field.text == QUERY
    runtime.search_editor_snapshot = lambda _: (None, None, None)
    assert runtime.prepare_bound_ime_search(PACKAGE, QUERY, field) is None


def observe(device, guard, steps, *, changes=None, **options):
    device.page = "input"
    return inspect_form(device, guard, PKG, {}, steps, Limits(max_observation_age_seconds=5),
                        lambda: 20, changes or Mock(), **options)


@pytest.mark.parametrize(("state", "description"), [("multiline", "多行"), ("unrecognized", "类型未知")])
@pytest.mark.parametrize("kind", ["app_button", "ime_search", None])
@pytest.mark.parametrize("before_input", [True, False])
def test_independent_focus_and_app_button_have_separate_evidence(state, description, kind, before_input):
    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    device.search_editor_observation = lambda _: (state, None)
    guard.review.return_value = form_review(device, submit_kind=kind, reason="PRIVATE",
                                          keyboard_bounds=dict(left=0, top=400, right=359, bottom=759))
    form = observe(device, guard, steps, before_input=before_input)
    assert form.app_button_only and form.value == ""
    assert bool(form.button) == (not before_input and kind == "app_button")
    request = guard.review.call_args.args[2]
    assert request["app_button_only"] and request["system_search_editor"] == state
    message, elapsed = steps.diagnose.call_args.args
    assert description in message and "焦点" in message and "PRIVATE" not in message and elapsed >= 0


@pytest.mark.parametrize(("before", "latest"), [(None, "unrecognized"), ("multiline", None),
                                               ("unrecognized", "search"), ("text", "multiline")])
def test_system_receiver_type_cannot_change_during_review(before, latest):
    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    device.search_editor_observation = Mock(side_effect=[(before, None), (latest, None)])
    guard.review.return_value = form_review(device)
    form = observe(device, guard, steps)
    with pytest.raises(ChatHalted, match="系统编辑器状态"):
        form_current(device, PKG, form, Limits(), lambda: 20, steps)


def test_only_app_button_authority_survives_an_inconclusive_review_and_missing_ime_report():
    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    device.search_editor_observation = Mock(side_effect=[("unrecognized", None), (None, None), (None, None)])
    guard.review.side_effect = [
        form_review(device, before_input=True, focused_search=False),
        form_review(device, before_input=True),
        form_review(device, submit_kind="ime_search", submit_bounds=dict(left=250, top=640, right=350, bottom=720),
                    keyboard_bounds=dict(left=0, top=400, right=359, bottom=759)),
    ]
    form = observe(device, guard, steps)
    assert form.app_button_only and form.system_editor is None
    submit = observe(device, guard, steps, before_input=False, app_button_only=form.app_button_only)
    assert submit.button is None


def test_app_focus_cannot_be_bound_to_a_receiver_inside_the_keyboard():
    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    device.search_editor_observation = lambda _: ("unrecognized", None)
    guard.review.return_value = form_review(device, keyboard_bounds=device.field.model_dump())
    with pytest.raises(ChatHalted, match="键盘区域重叠"):
        observe(device, guard, steps)


def test_hidden_keyboard_observation_without_a_connection_cannot_identify_the_receiver():
    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    device.search_editor_observation = lambda _: ("keyboard_hidden", None)
    with pytest.raises(ChatHalted, match="未能确认当前输入接收者"):
        observe(device, guard, steps)
    guard.review.assert_not_called()


@pytest.mark.parametrize(("state", "raw_has_label", "can_submit"), [
    ("search", True, True), ("search", False, True), (None, True, False), ("unrecognized", True, False),
])
def test_keyboard_only_labelled_readback_preserves_the_entire_query(state, raw_has_label, can_submit):
    from test_phone_ui_tree import editor, tree

    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    device.value = "搜索, 鲜花，电影?"
    device.search_editor_observation = lambda _: (state, None)
    raw = "搜索, " + device.value if raw_has_label else device.value
    field = device.field
    bounds = f"[{field.left},{field.top}][{field.right + 1},{field.bottom + 1}]"
    device.read_ui_tree = lambda: tree(editor(raw, resource_id=f"{PKG}:id/field", bounds=bounds))
    guard.review.return_value = form_review(device, submit_kind="ime_search", submit_label="搜索",
                                            submit_bounds=dict(left=278, top=679, right=349, bottom=735),
                                            keyboard_bounds=dict(left=0, top=480, right=359, bottom=759))
    if not can_submit:
        with pytest.raises(ChatHalted):
            observe(device, guard, steps, query=device.value, before_input=False)
        return
    form = observe(device, guard, steps, query=device.value, before_input=False)
    assert form.value == device.value and form.button is not None
    assert form_current(device, PKG, form, Limits(), lambda: 20, steps)


def test_focus_switch_in_the_same_bounds_during_visual_review_invalidates_the_binding():
    from test_phone_ui_tree import editor, tree

    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    field = device.field
    bounds = f"[{field.left},{field.top}][{field.right + 1},{field.bottom + 1}]"
    identity = ["search_field"]
    device.read_ui_tree = lambda: tree(editor("PRIVATE", resource_id=identity[0], bounds=bounds))
    device.search_editor_observation = lambda _: ("unrecognized", None)

    def review(*args):
        identity[0] = "another_field"
        return form_review(device)

    guard.review.side_effect = review
    form = observe(device, guard, steps, replace_contents=True)
    with pytest.raises(ChatHalted, match="输入接收框在复核时发生改变"):
        form_current(device, PKG, form, Limits(), lambda: 20, steps)
    assert "PRIVATE" not in repr(steps.diagnose.call_args_list)


@pytest.mark.parametrize("when", ["review", "dispatch"])
@pytest.mark.parametrize("state", ["search", "multiline"])
def test_known_native_button_cannot_be_relabelled_by_visual_review(when, state):
    from test_phone_ui_tree import button, tree

    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    box = device.submit_box
    bounds = f"[{box.left},{box.top}][{box.right + 1},{box.bottom + 1}]"
    label = ["搜索" if when == "dispatch" else "发送"]
    device.read_ui_tree = lambda: tree(button(label[0], bounds=bounds))
    device.search_editor_observation = lambda _: (state, None)
    guard.review.return_value = form_review(device)
    form = observe(device, guard, steps, before_input=False)
    if when == "dispatch":
        label[0] = "发送"
    with pytest.raises(ChatHalted, match="页面搜索按钮冲突"):
        form_current(device, PKG, form, Limits(), lambda: 20, steps)


@pytest.mark.parametrize("mistake", ["prefilled called placeholder", "different text called query"])
def test_a_blind_value_contradicted_by_the_unknown_native_editor_cannot_dispatch(mistake):
    from test_phone_search_acceptance import GOAL, QUERY, ReportedEditor, SERVICE
    from test_phone_search_loop import execute

    device = ReportedEditor(SERVICE.replace("0x80001", "0xf1"))
    device.value = QUERY if mistake.startswith("prefilled") else "PRIVATE DIFFERENT CONTENT"
    model, steps = Mock(), []

    def review(screen, candidate, request, timeout):
        assert QUERY not in repr(request) and device.value not in repr(candidate)
        if mistake.startswith("prefilled"):
            return form_review(device, contents="placeholder", field_value=None)
        return form_review(device, contents="entered_text", field_value=QUERY)

    model.review.side_effect = review
    with pytest.raises(ChatHalted, match="原生内容与视觉读回冲突"):
        execute(device, GOAL, model, steps, query=QUERY)
    model.review.assert_called_once()
    assert not device.calls and not steps[-1].get("receipts") and not device.held
    assert "原生内容与视觉读回冲突" in steps[-1]["attempts"][-1]["reason"]
    assert QUERY not in repr(steps) and "PRIVATE" not in repr(steps)


@pytest.mark.parametrize(("text", "hint", "showing", "contents", "blind", "conflict"), [
    ("推荐词", "推荐词", None, "placeholder", None, False),
    ("推荐词", "", None, "placeholder", None, False),
    ("原词", "原词", "true", "placeholder", None, False),
    ("原词", "", None, "placeholder", None, True),
    ("原词", "原词", "true", "entered_text", "原词", True),
    ("已填内容", "", "false", "placeholder", None, True),
    ("已填内容", "", None, "empty", None, True),
    ("", "", None, "entered_text", "原词", False),
    ("原词", "搜索", "false", "entered_text", "原词", False),
])
def test_visual_readback_preserves_unknown_hint_and_missing_accessibility_text(text, hint, showing, contents, blind, conflict):
    from test_phone_ui_tree import editor, tree

    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    field = device.field
    bounds = f"[{field.left},{field.top}][{field.right + 1},{field.bottom + 1}]"
    flags = {"showing_hint_text": showing} if showing else {}
    device.read_ui_tree = lambda: tree(editor(text, hint=hint, bounds=bounds, **flags))
    device.search_editor_observation = lambda _: ("unrecognized", None)
    guard.review.return_value = form_review(device, contents=contents, field_value=blind)
    if conflict:
        with pytest.raises(ChatHalted, match="原生内容与视觉读回冲突"):
            observe(device, guard, steps, query="原词")
    else:
        form = observe(device, guard, steps, query="原词")
        assert form.value == (blind or "")
        assert "原词" not in repr(form)


@pytest.mark.parametrize(("native", "visual", "before_paste", "expected"), [
    ("霁鸢绮岚笺翎\u00a0", "霁鸢绮岚笺翎", "霁鸢绮岚笺翎\u00a0",
     ("安卓读数 7 个字符，原词 6 个字符，首处差异在第 7 位", "仅首尾空白不同",
      "U+00A0", "视觉读数与原词一致", "安卓读数与粘贴前相同")),
    ("霁鸢绮岚笺翎", "霁鸢绮岚笺", "茶墨",
     ("安卓读数与原词一致", "视觉读数 5 个字符，原词 6 个字符，首处差异在第 6 位", "安卓读数与粘贴前不同")),
    ("霁鸢蜃岚笺翎", "霁鸢绮岚笺翎", None,
     ("安卓读数 6 个字符，原词 6 个字符，首处差异在第 3 位", "视觉读数与原词一致")),
])
def test_post_paste_conflict_attributes_the_difference_without_disclosing_text(native, visual, before_paste, expected):
    from test_phone_ui_tree import editor, tree

    query = "霁鸢绮岚笺翎"
    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    field = device.field
    bounds = f"[{field.left},{field.top}][{field.right + 1},{field.bottom + 1}]"
    device.read_ui_tree = lambda: tree(editor(native, bounds=bounds, hint="雾淞"))
    guard.review.return_value = form_review(device, contents="entered_text", field_value=visual, reason="鹤唳")

    with pytest.raises(ChatHalted, match="原生内容与视觉读回冲突") as error:
        observe(device, guard, steps, query=query, before_input=False, before_paste_text=before_paste)

    guard.review.assert_called_once()
    steps.diagnose.assert_called_once()
    diagnostic = steps.diagnose.call_args.args[0]
    for message in (str(error.value), diagnostic):
        assert all(fragment in message for fragment in expected)
        if before_paste is None:
            assert "与粘贴前" not in message
    candidate, request = guard.review.call_args.args[1:3]
    published = repr((candidate, request, diagnostic, str(error.value)))
    assert set("霁鸢绮岚笺翎蜃茶墨雾淞鹤唳").isdisjoint(published)


def test_original_query_appearing_in_a_previously_opaque_native_field_vetoes_a_paste():
    from test_phone_ui_tree import editor, tree

    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    device.search_editor_observation = lambda _: ("unrecognized", None)
    guard.review.return_value = form_review(device, contents="placeholder", field_value=None)
    form = observe(device, guard, steps, query="PRIVATE")
    assert not form.native_receiver and form.value == ""
    field = device.field
    bounds = f"[{field.left},{field.top}][{field.right + 1},{field.bottom + 1}]"
    device.read_ui_tree = lambda: tree(editor("PRIVATE", hint="搜索", bounds=bounds))
    with pytest.raises(ChatHalted, match="原生内容与视觉读回冲突"):
        form_current(device, PKG, form, Limits(max_observation_age_seconds=5), lambda: 20, steps)
    assert "PRIVATE" not in repr(steps.diagnose.call_args_list)


@pytest.mark.parametrize(("before_input", "reported", "query", "allowed"), [
    (True, "private-hint", "private-query", True),
    (False, "private-hint", "private-query", False),
    (True, "private-different", "private-query", False),
    (True, "private-hint", "private-hint", False),
])
def test_only_a_confirmed_nonquery_hint_can_resolve_a_literal_blind_read_before_paste(before_input, reported, query, allowed):
    from test_phone_ui_tree import editor, tree

    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    field = device.field
    bounds = f"[{field.left},{field.top}][{field.right + 1},{field.bottom + 1}]"
    device.read_ui_tree = lambda: tree(editor("private-hint", hint="private-static", bounds=bounds, showing_hint_text="true"))
    device.search_editor_observation = lambda _: ("multiline", None)
    guard.review.return_value = form_review(device, contents="entered_text", field_value=reported, reason="private-review")
    if allowed:
        form = observe(device, guard, steps, query=query, before_input=before_input)
        assert form.value == "" and form.review.contents == "entered_text"
    else:
        with pytest.raises(ChatHalted, match="原生内容与视觉读回冲突"):
            observe(device, guard, steps, query=query, before_input=before_input)
    guard.review.assert_called_once()
    reason, _ = steps.diagnose.call_args.args
    assert ("粘贴前" if before_input else "读回/提交前") in reason
    assert "原生明确占位" in reason and "视觉已输入文字" in reason
    assert "private" not in repr((steps.diagnose.call_args_list, guard.review.call_args.args[2]))


@pytest.mark.parametrize("change", [
    "unchanged", "lost hint", "matching hint", "confirmed flag", "no tree", "empty accessible text",
    "different path", "different id", "different bounds", "literal content", "unclear",
])
def test_soft_conflict_rechecks_only_once_on_the_same_receiver(change):
    from test_phone_ui_tree import editor, tree, view

    device, guard, steps, transitions = OpaqueSearchPage(), Mock(), Mock(), Mock()
    field = device.field
    bounds = f"[{field.left},{field.top}][{field.right + 1},{field.bottom + 1}]"
    value = "private-suggestion"

    def current():
        changed = transitions.wait.called
        if changed and change == "no tree":
            return None
        attributes = dict(hint="private-static", resource_id="editor", bounds=bounds)
        prefix = []
        text = value
        if changed:
            if change == "lost hint":
                attributes["hint"] = ""
            elif change == "matching hint":
                attributes["hint"] = value
            elif change == "confirmed flag":
                attributes["showing_hint_text"] = "true"
            elif change == "empty accessible text":
                text = ""
            elif change == "different path":
                prefix = [view("heading")]
            elif change == "different id":
                attributes["resource_id"] = "replacement"
            elif change == "different bounds":
                attributes["bounds"] = "[16,40][260,82]"
            elif change == "literal content":
                attributes["showing_hint_text"] = "false"
        return tree(*prefix, editor(text, **attributes))

    def review(screen, candidate, request, timeout):
        assert request["recheck_contents"] == (guard.review.call_count == 2)
        assert "private" not in repr((candidate, request))
        contents = "unclear" if change == "unclear" and request["recheck_contents"] else "placeholder"
        return form_review(device, contents=contents, field_value=None, reason="private-review")

    device.read_ui_tree = current
    device.search_editor_observation = lambda _: ("multiline", None)
    guard.review.side_effect = review
    if change in {"matching hint", "confirmed flag"}:
        form = observe(device, guard, steps, query="private-query", changes=transitions)
        assert form.value == "" and form.rechecked
    else:
        with pytest.raises(ChatHalted):
            observe(device, guard, steps, query="private-query", changes=transitions)
    rejected_before_model = {"no tree", "empty accessible text", "different path", "different id", "different bounds", "literal content"}
    assert guard.review.call_count == (1 if change in rejected_before_model else 2)
    transitions.wait.assert_called_once()
    assert "将只读复核一次" in steps.diagnose.call_args_list[0].args[0]
    assert "private" not in repr(steps.diagnose.call_args_list)


def test_attempts_distinguish_pending_focus_and_success_without_exposing_values(monkeypatch):
    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    now = [device.screenshot().captured_at]
    monkeypatch.setattr("phone_agent.search_visual.monotonic", lambda: now[0])
    device.search_editor_state = Mock(side_effect=[None, "text"])
    private = "PRIVATE FORM VALUE"

    def review(*args):
        now[0] += 1
        return form_review(device, focused_search=guard.review.call_count == 2,
                           contents="entered_text", field_value=private, reason=private)

    guard.review.side_effect = review
    assert observe(device, guard, steps).value == private
    attempts = [call.args for call in steps.diagnose.call_args_list]
    assert [duration for _, duration in attempts] == [1, 1]
    assert "未确认唯一搜索焦点" in attempts[0][0]
    assert "普通文本" in attempts[1][0] and "提交控件" not in attempts[1][0]
    assert private not in repr(attempts)


@pytest.mark.parametrize(("condition", "reason", "count"), [
    ("geometry", "有效编辑区坐标", 1), ("focus", "搜索焦点", 2), ("page", "页面或目标稳定", 1),
    ("expired", "截图已过期", 1), ("schema", "输出格式无效", 1), ("unavailable", "调用失败", 1),
    ("unsafe", "安全条件未通过", 1),
])
def test_failures_report_the_checked_condition_and_elapsed_time(condition, reason, count):
    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    if condition == "expired":
        old = replace(device.screenshot(), captured_at=0)
        device.screenshot = lambda: old
    guard.review.return_value = form_review(device, field_bounds=None if condition == "geometry" else device.field.model_dump(),
                                          focused_search=condition != "focus", same_page=condition != "page",
                                          screen_safe=condition != "unsafe", reason="PRIVATE")
    if condition == "schema":
        guard.review.return_value = Reply('{"PRIVATE": true}', 0, {})
    if condition == "unavailable":
        guard.review.side_effect = ModelError("PRIVATE")
    with pytest.raises(ChatHalted, match=reason):
        observe(device, guard, steps)
    attempts = [call.args for call in steps.diagnose.call_args_list]
    assert len(attempts) == count
    assert all(reason in message and seconds >= 0 for message, seconds in attempts)
    assert "PRIVATE" not in repr(attempts)


@pytest.mark.parametrize(("kind", "reason"), [
    ("two", "多个不同的焦点"), ("comment", "非搜索输入框"), ("button", "其他操作控件"),
    ("password", "涉及凭据"), ("other place", "位置不符"), ("other window", "其他窗口"),
])
def test_contradictory_native_focus_is_classified_without_exposing_content(kind, reason):
    from test_phone_ui_tree import button, editor, tree

    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    field = editor("PRIVATE", hint="写评论" if kind == "comment" else "搜索",
                   password="true" if kind == "password" else "false")
    nodes = [button("PRIVATE", focused="true")] if kind == "button" else [field]
    if kind == "two":
        nodes.append(editor("PRIVATE", bounds="[4,140][130,180]"))
    if kind == "other window":
        nodes.append(editor("PRIVATE", package="other.app"))
    device.read_ui_tree = lambda: tree(*nodes)
    guard.review.return_value = form_review(device, focused_search=True)
    with pytest.raises(ChatHalted, match=reason):
        observe(device, guard, steps)
    assert guard.review.call_count == int(kind == "other place")
    assert steps.diagnose.call_count == 1
    message, elapsed = steps.diagnose.call_args.args
    assert reason in message and "PRIVATE" not in message and elapsed >= 0


def test_focus_conflict_arriving_after_independent_review_blocks_dispatch_and_is_timed():
    from test_phone_search_recovery import execute
    from test_phone_ui_tree import editor, tree

    device = OpaqueSearchPage()
    updates = []

    class History:
        def append(self, event):
            updates.append(event)
            if event["status"] == "executing" and event.get("operation") == "输入搜索词":
                device.read_ui_tree = lambda: tree(editor("PRIVATE", hint="消息"))

    with pytest.raises(ChatHalted, match="非搜索输入框"):
        execute(device, lambda *args: form_review(device), History())
    assert device.calls == ["open"] and not device.held
    attempt = updates[-1]["attempts"][-1]
    assert "非搜索输入框" in attempt["reason"] and "PRIVATE" not in repr(updates)
    assert attempt["elapsed_ms"] >= 0


@pytest.mark.parametrize("name", [
    "FOCUS", "OWNER", "PASSWORD", "MESSAGE", "FIELD", "ACTION", "NO_SERVICE", "INACTIVE", "unknown",
])
def test_ime_block_reason_is_bounded_and_only_host_categories_leave_the_probe(name):
    from mobile.ime import EditorBlock

    device, guard, steps = OpaqueSearchPage(), Mock(), Mock()
    detail = "PRIVATE" if name == "unknown" else EditorBlock[name]
    device.search_editor_observation = Mock(return_value=("blocked", detail))
    with pytest.raises(ChatHalted):
        observe(device, guard, steps)
    attempts = [call.args for call in steps.diagnose.call_args_list]
    assert len(attempts) == (2 if name in {"INACTIVE", "NO_SERVICE"} else 1)
    assert all("系统编辑器阻塞" in reason and duration >= 0 for reason, duration in attempts)
    if isinstance(detail, EditorBlock):
        assert all(detail.value in reason for reason, _ in attempts)
    assert "PRIVATE" not in repr(attempts)
    guard.review.assert_not_called()


def test_searching_conversation_content_preserves_the_search_field_role():
    from phone_agent.ui_evidence import search_editor_role
    from test_phone_ui_tree import editor, tree

    assert search_editor_role(tree(editor(hint="搜索消息")).nodes[0]) == "search"
    assert search_editor_role(tree(editor(hint="填写回复")).nodes[0]) == "conversation"
    assert search_editor_role(tree(editor(resource_id="search_messages")).nodes[0]) == "search"


@pytest.mark.parametrize("name", ["PASSWORD", "MESSAGE", "OWNER", "FOCUS", None])
def test_hard_receiver_conflict_on_home_screen_stops_before_opening_search(name):
    from mobile.ime import EditorBlock
    from test_phone_search import QUERY
    from test_phone_search_loop import SearchPhone, execute

    device, model = SearchPhone(page="home"), Mock()
    detail = EditorBlock[name] if name else None
    device.search_editor_observation = Mock(return_value=("blocked", detail))
    with pytest.raises(ChatHalted, match=detail.value if detail else "未能确认当前输入接收者"):
        execute(device, f"搜索{QUERY}", model, [])
    assert not device.calls and not device.held
    model.decide.assert_not_called()
    model.review.assert_not_called()


@pytest.mark.parametrize(("name", "dump"), [
    ("FOCUS", "focus-mismatch"), ("OWNER", "owner"), ("PASSWORD", "password"),
    ("MESSAGE", "message"), ("FIELD", "number"), ("ACTION", "send"),
])
@pytest.mark.parametrize("existing", [False, True])
def test_native_search_tree_cannot_override_a_conflicting_system_receiver(name, dump, existing):
    from mobile.adb import ADB
    from mobile.device import MobileRuntime
    from mobile.ime import EditorBlock
    from test_mobile_search_editor import SERVICE, filtered
    from test_phone_search import QUERY
    from test_phone_search_loop import SearchPhone, execute

    # The native dump still reports the same ordinary focused search field and button.
    device = SearchPhone(value=QUERY if existing else "", submit=True, ime=False)
    model, steps = Mock(), []
    adb = Mock(spec=ADB)
    reports = {
        "focus-mismatch": b"focus-mismatch",
        "owner": filtered(SERVICE.replace(PKG, "different.app")),
        "password": filtered(SERVICE.replace("0x80001", "0x81")),
        "message": filtered(SERVICE.replace("0x80001", "0x20041")),
        "number": filtered(SERVICE.replace("0x80001", "0x2")),
        "send": filtered(SERVICE.replace("0x10000003", "0x4")),
    }
    adb.command.return_value = reports[dump]
    device.search_editor_observation = MobileRuntime(adb).search_editor_observation
    with pytest.raises(ChatHalted, match=EditorBlock[name].value):
        execute(device, f"搜索{QUERY}", model, steps)
    assert device.calls == [] and not device.held
    assert steps[-1]["attempts"][-1]["elapsed_ms"] >= 0
    assert EditorBlock[name].value in steps[-1]["attempts"][-1]["reason"]
    model.decide.assert_not_called()
    model.review.assert_not_called()


def test_receiver_switch_after_binding_the_native_ime_key_stops_only_submission():
    from mobile.ime import EditorBlock
    from test_phone_search import QUERY
    from test_phone_search_loop import SearchPhone, execute

    device, steps = SearchPhone(), []
    device.search_editor_observation = Mock(return_value=("search", None))
    prepare = device.prepare_bound_ime_search

    def bind_then_switch(*args):
        send = prepare(*args)
        device.search_editor_observation.return_value = ("blocked", EditorBlock.OWNER)
        return send

    device.prepare_bound_ime_search = bind_then_switch
    with pytest.raises(ChatHalted, match=EditorBlock.OWNER.value):
        execute(device, f"搜索{QUERY}", Mock(), steps)
    assert device.calls == ["text"] and not device.held


def test_unclassified_legacy_receiver_block_vetoes_native_search():
    from test_phone_search import QUERY
    from test_phone_search_loop import SearchPhone, execute

    device, model = SearchPhone(ime=False, submit=True), Mock()
    device.search_editor_state = lambda package: "blocked"
    with pytest.raises(ChatHalted, match="未能确认当前输入接收者"):
        execute(device, f"搜索{QUERY}", model, [])
    assert not device.calls and not device.held
    model.review.assert_not_called()


@pytest.mark.parametrize("name", ["NO_SERVICE", "INACTIVE"])
def test_native_app_button_and_input_remain_available_without_a_soft_keyboard(name):
    from mobile.ime import EditorBlock
    from test_phone_search import QUERY
    from test_phone_search_loop import SearchPhone, execute
    from test_phone_verification import goal_review

    device, model = SearchPhone(ime=False, submit=True), Mock()
    device.search_editor_observation = Mock(return_value=("blocked", EditorBlock[name]))
    model.review.return_value = goal_review()
    assert execute(device, f"搜索{QUERY}", model, [])["status"] == "completed"
    assert device.calls == ["text", "button"]
