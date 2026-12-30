"""Run an authorized search using native controls and independently reviewed form evidence."""
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
from time import monotonic
from typing import Any, Literal

from mobile.adb import DeviceError
from mobile.ime import EditorBlock
from mobile.ui_tree import UiNode
from perception.screenshot import Screenshot, ScreenshotError
from phone_agent.actions import apply_move, read_device
from phone_agent.changes import watch_changes
from phone_agent.control import ChatHalted
from phone_agent.decisions import GoalCheck, Search, SearchArgs, TextArgs, TextInput, valid_search_query
from phone_agent.grounding import (
    Grounding,
    SearchEntryConflict,
    dispatch_entry,
    search_entry_source,
)
from phone_agent.search_controls import (
    CLEAR_IDS, CLEAR_LABELS, EDITOR_HEADINGS, ENTRY_IDS, ENTRY_LABELS,
    find_native_entry, find_submit_button, identified_node, in_search_row, is_native_result,
)
from phone_agent.search_region import accepts_editor, search_region
from phone_agent.search_visual import (
    APP_BUTTON_ONLY, EditorConflict, FocusReviewBudget, FocusReviewTimeout, GeometryConflict, SearchConflict, VisibleForm,
    _center, _window, adjacent_button, can_ocr_search_text, check_recipient, checked_form,
    editor_snapshot, editor_status, focused_editor, has_query_completion, inspect_form, labelled_editor_text,
    native_bounds, native_editor_value, same_control, same_editor, require, search_tree, searched_field_role,
)
from phone_agent.skill import SkillContext, SkillRejected, SkillResult
from phone_agent.steps import dispatch_input
from phone_agent.target_identity import TargetFingerprint, TargetIdentity, compare_targets, compatible_editors
from phone_agent.text_input import READBACK_ISSUES as _READBACK_ISSUES, SearchReadback, query_matches as _query_matches
from phone_agent.ui_actions import SensitiveScreen, _current_tree
from phone_agent.ui_evidence import (
    _in_webview, _under, bind_tap, simple_labels, unique_node, usable_point,
)
from runtime.policy import SafetyPolicy
from core.settings import Limits


@dataclass(frozen=True)
class SearchResult:
    submitted: bool
    evidence: str
    dispatched: bool
    text_dispatched: bool
    query_present: bool
    entry_opened: bool = False
    needs_editor_review: bool = False
    live_results: bool = False
    native_evidence: str | None = None

    @property
    def query_entered(self):
        return self.text_dispatched or self.query_present


@dataclass(frozen=True)
class _SearchScreen:
    native_receiver: UiNode | None
    button: UiNode | None
    clear: UiNode | None = None
    editing_page: bool = False
    activation: Literal["focus", "transition"] | None = None
    multi_window: bool = False
    # This changes how to prove the receiver, not the identity of the native controls.
    needs_review: bool = field(default=False, compare=False)
    check_issue: str | None = field(default=None, compare=False)
    search_role: Literal["search", "suggestions", "autocomplete"] | None = field(default=None, compare=False)
    display_rotation: int | None = field(default=None, compare=False)
    connection: bytes | None = field(default=None, compare=False, repr=False)
    window: bytes | None = field(default=None, compare=False, repr=False)
    ocr_text: str | None = field(default=None, repr=False)
    ocr_screen: Screenshot | None = field(default=None, compare=False, repr=False)
    check_editor: UiNode | None = field(default=None, compare=False, repr=False)
    editor_count: int | None = field(default=None, compare=False)
    entry_candidates: dict | None = field(default=None, compare=False, repr=False)
    live_result: str | None = field(default=None, compare=False)
    read_source: str = field(default="active_window", compare=False)
    bound_search_paste: bool = field(default=False, compare=False)

    @property
    def labelled_body(self):
        node = self.native_receiver
        if not node:
            return None
        if self.bound_search_paste and node.focused and node.hint_present and not node.hint:
            return labelled_editor_text(node)
        return None

    def native_matches(self, query):
        body = self.labelled_body
        return body == query if body is not None else _query_matches(self.native_receiver, query)

    @property
    def value(self):
        if self.ocr_text is not None:
            return self.ocr_text
        body = self.labelled_body
        if body is not None:
            return body
        return native_editor_value(self.native_receiver) if self.native_receiver else None


_NO_NATIVE_FORM = _SearchScreen(None, None)
_NATIVE_INPUT_ISSUES = {
    "ambiguous_editor": "当前无法唯一确认要输入的搜索框。",
    "editor_unavailable": "粘贴前未能再次读到可用的原生搜索框。",
    "receiver_changed": "粘贴前读到的输入控件已改变。",
    "input_focus_lost": "粘贴前未能再次确认原生输入焦点。",
    "input_value_changed": "输入前搜索框中的文字发生变化，无法确认可直接插入。",
    "search_evidence_changed": "粘贴前未能再次确认搜索框身份及对应的页面控件。",
    "app_controls_unavailable": "粘贴前未能再次确认应用窗口中的搜索控件可见且无遮挡。",
    "button_changed": "粘贴前两次读取的搜索按钮位置、标识或可用状态不同。",
    "window_changed": "粘贴前无法确认原来的应用窗口。",
    "connection_changed": "粘贴前无法确认原来的系统输入连接。",
    "rotation_changed": "粘贴前无法确认设备显示方向保持一致。",
}


def _screen_without_editor(tree, device):
    evidence = {}
    entry = find_native_entry(tree, evidence)
    return _SearchScreen(None, entry, editing_page=evidence["android_selection"] == "already_on_search_page",
                         entry_candidates=evidence)


def _clear_query_button(tree, package, editor):
    labels = {label for node in tree.nodes for label in (node.text, node.description)} & CLEAR_LABELS
    bound = (bind_tap(tree, package, label) for label in labels)
    return unique_node(t.node for t in bound if t and t.node.resource_id.rsplit("/", 1)[-1] in CLEAR_IDS
                       and editor.path[:-1] and t.node.path[:-1] == editor.path[:-1]
                       and simple_labels(tree, t.node, CLEAR_LABELS | {""}))


def _system_search_focus(device, package, remaining, state=None):
    if state is not None:
        return state == "search"
    for method in ("search_editor_active", "has_ime_search"):
        probe = getattr(device, method, None)
        if callable(probe):
            remaining()
            value = probe(package)
            remaining()
            if isinstance(value, bool):
                return value


def _has_search_heading(tree, editor):
    """A passive heading below the form, separate from query text and suggestion chips."""
    for node in tree.nodes:
        if (not node.enabled or node.clickable or node.class_name not in {"android.widget.TextView", "android.view.View"}
                or node.bounds[1] < editor.bounds[3]
                or not EDITOR_HEADINGS.intersection((node.text, node.description))):
            continue
        if not _in_webview(tree, node) and not any(parent.clickable and _under(node, parent) for parent in tree.nodes):
            return True
    return False


def _target(form):
    native = isinstance(form, _SearchScreen)
    confirmed = bool(form.search_role) if native else form.review.focused_search
    observed = (form.native_receiver or form.check_editor) if native else form.native_receiver
    return TargetFingerprint(observed, form.window, form.connection, form.display_rotation,
                             form.editor_count, confirmed)


def native_search_result(device, package, query, remaining):
    """Use the app's own result-list semantics when exposed after a confirmed submission."""
    tree, _ = _current_tree(device, remaining, expected_package=package)
    return is_native_result(tree, package, query)


def _native_input_issue(page, current, replacing, identity):
    if current.check_issue or identity.issue:
        return current.check_issue or identity.issue
    if current.activation:
        return "input_focus_lost"
    if not replacing and page.value != current.value:
        return "input_value_changed"
    if page.search_role == "suggestions" and (not current.search_role or current.needs_review):
        return "search_evidence_changed"
    return None


def _search_screen(device, package, query, remaining, receiver, *, entered, replacing=False, entry_point=None,
                   entry_source=None, submit_point=None, bound_editor=None, observe_completions=None, require_focus=False):
    app_window = getattr(device, "read_focused_app_editor", None)
    ime_window = getattr(device, "read_ime_search_editor", None)
    fallback = partial(ime_window, package) if callable(ime_window) else None
    if callable(app_window):
        fallback = partial(app_window, package, submit_point)
    tree, multi = search_tree(device, package, remaining, fallback=fallback)
    if not tree or tree.sole_package != package or package == "com.android.systemui":
        return None
    editors = [n for n in tree.nodes if n.class_name == "android.widget.EditText"]
    if not editors:
        return _SearchScreen(None, None, editing_page=True) if multi else _screen_without_editor(tree, device)
    if (sum(n.focused for n in editors) > 1 or (replacing and len(editors) > 1 and
            sum(n.enabled and n.editable is not False and searched_field_role(tree, n) == "search" for n in editors) > 1)):
        return replace(_NO_NATIVE_FORM, check_issue="ambiguous_editor", editor_count=len(editors))
    try:
        editor = focused_editor(tree, package) or unique_node(editors)
    except SearchConflict:
        if bound_editor or require_focus:
            raise
        return None
    if (bound_editor or require_focus) and not (editor and editor.focused and editor.enabled and editor.editable is not False
                                               and editor.password is False and not _in_webview(tree, editor)):
        return replace(_NO_NATIVE_FORM, check_issue="input_focus_lost", check_editor=editor, multi_window=multi,
                       display_rotation=tree.display_rotation)
    if not editor or editor.password is not False or not editor.enabled or editor.editable is False or _in_webview(tree, editor):
        return None
    if not accepts_editor(search_region(tree, package), native_bounds(editor)):
        return None
    if editor.focused:
        require(usable_point(tree, editor), "安卓输入框中央与其他可操作控件重叠，无法确认输入目标。")
    role = searched_field_role(tree, editor)
    clickable = not multi and editor.clickable and usable_point(tree, editor)
    if role == "conversation" or (not editor.focused and not clickable):
        return None

    def activation(detail=None):
        button = find_submit_button(tree, editor, True)
        if not button:
            return None
        if detail is None:
            _, detail, _ = editor_snapshot(device, package, locating_entry=True)
        if detail in {None, EditorBlock.NO_SERVICE}:
            return None
        window = _window(device, package)
        transition = editor.focused or role != "search" or editor.contains(*entry_point)
        if transition and not (detail is EditorBlock.NULL_FIELD and entry_source and
                               (entry_source.navigation_control or (entry_source.window and window != entry_source.window))):
            return None
        if window:
            return _SearchScreen(editor, button, activation="transition" if transition else "focus", window=window)

    if entry_point and not editor.focused:
        if any(n.focused for n in tree.nodes) or (not entry_source and (role != "search" or editor.contains(*entry_point))):
            return None
        return activation()
    try:
        state, restricted, connection = receiver() if editor.focused else (None, False, None)
    except EditorConflict as exc:
        if exc.detail is EditorBlock.NULL_FIELD and entry_point and entry_source and clickable and len(editors) == 1:
            return activation(exc.detail)
        raise
    def form_controls(tree, editor, role):
        ready = editor.focused and native_editor_value(editor) == query
        unique_field = (editor.focused and state != "blocked"
                        and sum(n.class_name == "android.widget.EditText" for n in tree.nodes) == 1)
        contextual = role is None and unique_field and _has_search_heading(tree, editor)
        populated = (unique_field and not bound_editor and role != "conversation"
                     and editor.showing_hint is not True and (editor.showing_hint is False or editor.hint != query)
                     and (ready or labelled_editor_text(editor) == query or
                          (not editor.text and (editor.showing_hint is False or _clear_query_button(tree, package, editor)))))
        button = None
        if (not multi or app_window) and (ready or entered or bound_editor or contextual or populated):
            button = find_submit_button(tree, editor, contextual or restricted or state == "search_keyboard_unconfirmed")
        if button and not identified_node(button, ENTRY_IDS, ENTRY_LABELS):
            if populated and in_search_row(tree, editor, button) and (
                    has_query_completion(tree, editor, query) or
                    (not contextual and role is None and not multi and observe_completions and observe_completions(tree, editor))):
                role = "autocomplete"
            elif contextual:
                role = "suggestions"
        return role, ready, button

    role, ready, button = form_controls(tree, editor, role)
    window = None
    # The point-specific window sample confirms that no overlay covers the button.
    # Re-evaluate its form, including its actual text, even if other suggestions have rotated.
    if multi and button and submit_point != button.center:
        def failed_sample(issue, sample=None):
            # Keep a failed observation available to diagnostics only. It cannot receive input.
            observed = None
            if sample:
                fields = [node for node in sample.nodes if node.class_name == "android.widget.EditText"]
                observed = unique_node(n for n in fields if n.focused) or unique_node(fields)
            return replace(_NO_NATIVE_FORM, check_issue=issue, check_editor=observed, multi_window=True,
                           display_rotation=sample.display_rotation if sample else None)

        if submit_point is not None and not button.contains(*submit_point):
            return failed_sample("button_changed", tree)
        window = _window(device, package)
        exposed, _ = _current_tree(device, remaining, expected_package=package, read=partial(app_window, package, button.center))
        if not exposed and ready and (bound_editor or role == "search" or state == "search"):
            # The field-only read is sufficient for the separately checked IME search key.
            button = None
        else:
            if not exposed or exposed.sole_package != package:
                return failed_sample("app_controls_unavailable")
            if (tree.display_rotation is not None and exposed.display_rotation is not None
                    and exposed.display_rotation != tree.display_rotation):
                return failed_sample("rotation_changed", exposed)
            sampled_editors = [n for n in exposed.nodes if n.class_name == "android.widget.EditText"]
            if sum(n.focused for n in sampled_editors) > 1:
                return failed_sample("ambiguous_editor", exposed)
            current = focused_editor(exposed, package)
            if not current:
                return failed_sample("input_focus_lost", exposed)
            if (_in_webview(exposed, current) or not accepts_editor(search_region(exposed, package), native_bounds(current))
                    or not usable_point(exposed, current)):
                return failed_sample("app_controls_unavailable", exposed)
            current_role, ready, current_button = form_controls(exposed, current, searched_field_role(exposed, current))
            if current_role == "conversation":
                return failed_sample("search_evidence_changed", exposed)
            if role and not current_role and not bound_editor:
                return failed_sample("search_evidence_changed", exposed)
            if not same_editor(editor, current):
                # Bind both window samples independently. The first IME marker cannot stand in for a second reading.
                first = TargetFingerprint(editor, window, None, tree.display_rotation, len(editors), bool(role))
                window = _window(device, package)
                second = TargetFingerprint(current, window, None, exposed.display_rotation,
                                           len(sampled_editors), bool(current_role))
                check = compare_targets(first, second, after_paste=bound_editor is not None)
                if check.issue:
                    return failed_sample(check.issue, exposed)
            if not current_button or not current_button.contains(*button.center):
                return failed_sample("button_changed", exposed)
            tree, editor, button, role = exposed, current, current_button, current_role
    has_role = role in {"search", "suggestions", "autocomplete"}
    identified = has_role or (editor.focused and _system_search_focus(device, package, remaining, state))
    # Replacing old contents needs only a bound search field; appending also needs proof of an empty buffer.
    uncertain = state in {"unrecognized", "keyboard_hidden", "search_keyboard_unconfirmed"}
    review = (uncertain and not (replacing and has_role)) or (
        not has_role and (state == "multiline" or (replacing and not identified)))
    if editor.text == query and labelled_editor_text(editor) is not None:
        review = True
    if not (identified or review or bound_editor or (multi and not app_window)
            or (entered and button and adjacent_button(native_bounds(editor), native_bounds(button)))):
        return None
    clear = _clear_query_button(tree, package, editor) if not (multi or replacing) and editor.focused and not ready else None
    if replacing or connection is None or uncertain or state == "blocked" or role in {"suggestions", "autocomplete"}:
        window = _window(device, package)
    return _SearchScreen(editor, button if ready or bound_editor or role == "autocomplete" else None, clear, multi_window=multi, needs_review=review,
                         search_role=role, display_rotation=tree.display_rotation, connection=connection, window=window,
                         live_result=is_native_result(tree, package, query) if ready and not (button or multi) else None,
                         editor_count=sum(n.class_name == "android.widget.EditText" for n in tree.nodes),
                         read_source="focused_app_window" if multi else "active_window")


def run_search(device, *, package, query, chat, context, steps, remaining, serial, guard=None, limits=None,
               after_entry=False, entry_source=None, focused_empty_only=False, submit_existing_only=False,
               expected_field_bounds=None, changes=None, on_editor_ready=None):
    """Bind each search operation to the current editor and record its receipt once."""
    actions = context.setdefault("actions", [])
    start = len(actions)
    entered, typed, present = after_entry, False, False

    def result(reason, *, submitted=False, review=False, live_results=False, native_evidence=None):
        return SearchResult(submitted, reason, len(actions) > start, typed, present, entered, review, live_results, native_evidence)

    if not package or not valid_search_query(query) or any(s.strip() for s in context.get("extra_forbidden", ())):
        return result("当前搜索缺少可绑定的授权。")
    limits = limits or Limits()
    focus_budget = FocusReviewBudget(limits)
    steps.input_texts.add(query)
    if submit_existing_only:
        text = dict(action="text", args=dict(text=query))
        last = next((a for a in reversed(actions) if a.get("search_entry_package") == package or a["move"] != text), {})
        entered |= last.get("search_entry_package") == package
    replace_query = None
    if chat.prepare_search_replacement and not (focused_empty_only or submit_existing_only):
        replace_query = chat.prepare_search_replacement(serial)
    native_tap = getattr(device, "tap_ui_target", None)
    pixel_tap = getattr(device, "tap", None)
    input_form = paste_target = before_text = refocused_window = None
    input_rejection = None
    requested_field_bounds = expected_field_bounds
    app_only, before_input = False, not submit_existing_only
    reported = set()

    def receiver(*, locating_entry=False):
        nonlocal app_only
        start = monotonic()
        remaining()
        state, detail, connection = editor_snapshot(device, package, locating_entry=locating_entry)
        require(state != "blocked" or detail, "系统编辑器阻塞，未能确认当前输入接收者。")
        app_only |= state in APP_BUTTON_ONLY or (state == "blocked" and not locating_entry)
        if state in APP_BUTTON_ONLY and state not in reported:
            steps.diagnose(editor_status(state), monotonic() - start)
            reported.add(state)
        return state, app_only, connection

    def observe_completions(tree, editor):
        if not chat.read_search_completions:
            return False
        remaining()
        screen = device.screenshot()
        region = search_region(tree, package, screen)
        if tree.window_bounds and not region:
            return False
        found = chat.read_search_completions(screen, native_bounds(editor), query, remaining(), app_region=region)
        remaining()
        return found and monotonic() - screen.captured_at <= limits.max_observation_age_seconds

    readback = SearchReadback(package, query, chat, steps, remaining, limits)

    def record_match(before, after, stage, *, text_matches=None):
        if stage not in reported:
            steps.record_native_search_check(None, before, after, stage=stage,
                                             identity_status=TargetIdentity.SAME_LOGICAL_TARGET,
                                             native_text_matches=text_matches)
            reported.add(stage)

    def record_readback(page, *, ocr_fallback=False):
        readback.record_readback(page, typed=typed, ocr_fallback=ocr_fallback)

    def native(*, entry_point=None, submit_point=None, rebind=False, require_focus=False, allow_completion_image=True):
        nonlocal present
        start = monotonic()
        bound = input_form.native_receiver if typed and input_form else None
        try:
            for attempt in range(2):
                page = _search_screen(device, package, query, remaining, receiver, entered=entered, entry_point=entry_point,
                                      entry_source=entry_source, replacing=replace_query is not None, submit_point=submit_point,
                                      bound_editor=bound, require_focus=require_focus,
                                      observe_completions=observe_completions if allow_completion_image and not typed else None)
                if page and page.check_issue == "ambiguous_editor":
                    if attempt == 0:
                        continue
                    if bound or require_focus:
                        steps.record_native_search_check("ambiguous_editor", input_form, page,
                            stage="POST_PASTE_READBACK" if bound else "PRE_PASTE_DISPATCH", identity_status=TargetIdentity.AMBIGUOUS)
                    if not bound and not guard:
                        return page
                    raise SearchConflict(_READBACK_ISSUES["ambiguous_editor"] if bound else _NATIVE_INPUT_ISSUES["ambiguous_editor"])
                node = page.native_receiver if page else None
                if not bound or not page or not (node or page.check_issue):
                    break
                window = page.window or (_window(device, package) if input_form.window else None)
                if page.window != window:
                    page = replace(page, window=window)
                identity = compare_targets(paste_target, _target(page), after_paste=True)
                if not identity.issue and not page.check_issue and paste_target.search_confirmed:
                    page = replace(page, bound_search_paste=True)
                text_matches = page.native_matches(query) if node else _query_matches(page.check_editor, query)
                if attempt == 0 and not page.check_issue and identity.status == TargetIdentity.AMBIGUOUS:
                    continue
                break
            if bound and page and (node or page.check_issue):
                issue = page.check_issue or identity.issue
                if issue:
                    steps.record_native_search_check(issue, input_form, page, stage="POST_PASTE_READBACK",
                                                     native_text_matches=text_matches, identity_status=identity.status)
                    raise SearchConflict(_READBACK_ISSUES.get(issue, "粘贴后未能核对应用窗口中的搜索控件，已停止提交。"))
                if identity.status == TargetIdentity.SAME_LOGICAL_TARGET:
                    record_match(input_form, page, "POST_PASTE_TARGET_MATCH", text_matches=text_matches)
                if text_matches:
                    page = replace(page, needs_review=False)
        except (SearchConflict, SensitiveScreen) as exc:
            steps.diagnose(str(exc), monotonic() - start)
            raise
        constraint = requested_field_bounds if rebind else expected_field_bounds
        if constraint and not bound and (not node or not same_control(native_bounds(node), constraint)) and not (page and page.check_issue):
            return _NO_NATIVE_FORM
        if typed and node and (bound or page.search_role):
            record_readback(page)
        if page and page.search_role == "suggestions" and not page.needs_review and "suggestions" not in reported:
            steps.diagnose("安卓已确认唯一聚焦的编辑框、相邻搜索按钮和搜索建议页标题。", monotonic() - start)
            reported.add("suggestions")
        if (node and not page.activation and node.showing_hint is not True
                and node.text == query and labelled_editor_text(node) is None):
            present = True
        return page or _NO_NATIVE_FORM

    with (nullcontext(changes) if changes is not None else watch_changes(device, chat.control, remaining)) as changes:
        def visual(node=None, *, retry=None, submit_only=False, readback_page=None):
            nonlocal app_only
            require(guard, "需要独立核对当前输入焦点是否在搜索框。")
            def verify_text(screen, current_node):
                current = replace(readback_page, native_receiver=current_node, ocr_screen=None, ocr_text=None,
                                  read_source="focus_recheck")
                return bool(read_field(android_field(current), prior=readback_page if readback_page.ocr_screen else None, screen=screen))

            form = inspect_form(device, guard, package, context, steps, limits, remaining, changes,
                                app_button_only=app_only, query=query, before_input=before_input, after_entry=entered,
                                before_paste_text=before_text, replace_contents=before_input and bool(replace_query),
                                recheck_receiver=retry, verified_editor=node if submit_only else None,
                                verify_readback=verify_text if readback_page else None,
                                focus_budget=focus_budget)
            already_bound = typed and same_editor(input_form.native_receiver, form.native_receiver)
            try:
                form.bind_editor(node, None if already_bound or submit_only else expected_field_bounds,
                                 record_geometry=steps.record_geometry)
            except GeometryConflict as exc:
                # The field can disappear from the hierarchy while the reviewer reads the screenshot.
                exc.receiver, exc.window = node, form.window
                exc.connection, exc.display_rotation = form.connection, form.display_rotation
                raise
            app_only |= form.app_button_only
            return form

        def observe_page(node=None, *, before_dispatch=None):
            try:
                if before_dispatch is not None:
                    return checked_form(device, package, before_dispatch, limits, remaining, steps,
                                        refresh=lambda n: visual(n, retry=n))
                return visual(node)
            except (GeometryConflict, FocusReviewTimeout) as exc:
                geometry_error = isinstance(exc, GeometryConflict)
                outside_region = geometry_error and exc.geometry.get("native_outside_candidate_region")
                receiver_at_review = getattr(exc, "receiver", node)
                prior_window = getattr(exc, "window", getattr(before_dispatch, "window", None))
                prior_connection = getattr(exc, "connection", getattr(before_dispatch, "connection", None))
                prior_rotation = getattr(exc, "display_rotation", getattr(before_dispatch, "display_rotation", None))
                start = monotonic()
                reason = "搜索框身份待确认，正在重新读取安卓窗口、输入焦点和搜索控件。"
                steps.update("verifying", observation=reason, target_resolution="unknown")
                steps.diagnose(reason, 0)

                def confirm_from_android():
                    current = native(rebind=before_dispatch is not None and not typed, allow_completion_image=False)
                    field = current.native_receiver
                    if not field:
                        return None
                    if before_dispatch and geometry_error and receiver_at_review is None:
                        return None
                    for previous in (receiver_at_review, node):
                        require(not previous or same_editor(previous, field), "复核期间原生输入接收框已改变。")
                    window = current.window or (_window(device, package) if prior_window else None)
                    check_recipient(prior_window, prior_connection, window, current.connection)
                    if prior_rotation is not None:
                        require(current.display_rotation == prior_rotation, "复核期间无法确认屏幕方向保持一致。")
                    if outside_region:
                        return None
                    if not field.focused or current.needs_review:
                        return None
                    if typed:
                        if not input_form.native_receiver or current.native_matches(query) is not True:
                            return None
                    elif not current.search_role:
                        return None
                    return current

                current = changes.wait_until(confirm_from_android, timeout=.8, interval=.8)
                if not current:
                    exc.args = (str(exc) + " 只读复核后，当前搜索框仍缺少可独立确认的安卓证据。",)
                    raise
                steps.update("verifying", observation="已从安卓重新确认当前搜索框。", target_resolution="confirmed")
                steps.diagnose("已从安卓重新确认当前搜索框。", monotonic() - start)
                return current

        def reviewed(page):
            if isinstance(page, _SearchScreen) and page.search_role == "autocomplete" and not typed:
                if page.ocr_screen:
                    return page
                if _query_matches(page.native_receiver, query) is not True:
                    current = read_field(android_field(page))
                    require(current, "已看到搜索联想，本地未能从输入框读回完整原词，已停止提交。")
                    return current
            return observe_page(page.native_receiver) if isinstance(page, _SearchScreen) and page.needs_review else page

        def read_ocr(screen, node, *, prior=None, autocomplete=False):
            return readback.read_ocr(screen, node, prior=prior, autocomplete=autocomplete)

        def android_field(page, *, submit_point=None):
            node = page.native_receiver
            matches = page.native_matches(query)
            if not typed or page.read_source == "focus_recheck":
                record_readback(page)
            if not node or not node.focused or matches is True or (node.text and matches is False):
                return page

            # The active hierarchy and the focused application window can publish at
            # different times. Read the latter before paying for a screenshot.
            reader = getattr(device, "read_focused_app_editor", None)
            if not page.multi_window and callable(reader):
                tree, _ = _current_tree(device, remaining, expected_package=package,
                                        read=partial(reader, package, submit_point))
                if tree is None:
                    foreground = read_device(device, "foreground_package", remaining)
                    require(not foreground or foreground == package, "读回搜索框时前台应用已改变，已停止提交。")
                else:
                    field = focused_editor(tree, package)
                    require(field and tree.sole_package == package and not _in_webview(tree, field),
                            _READBACK_ISSUES["input_focus_lost"])
                    expected = _target(page)
                    observed = replace(expected, editor=field, rotation=tree.display_rotation,
                                       window=_window(device, package) if page.window else None,
                                       editor_count=sum(n.class_name == "android.widget.EditText" for n in tree.nodes),
                                       search_confirmed=searched_field_role(tree, field) == "search")
                    identity = compare_targets(expected, observed, after_paste=True)
                    if identity.issue:
                        raise SearchConflict(_READBACK_ISSUES.get(identity.issue, _READBACK_ISSUES["receiver_changed"]))
                    if submit_point:
                        button = find_submit_button(tree, field, app_only)
                        require(button and button.contains(*submit_point), "搜索按钮在提交前已改变。")
                    page = replace(page, native_receiver=field, read_source="focused_app_window")
                    record_readback(page)
            return page

        def read_field(page, *, prior=None, screen=None, allow_ocr=True):
            node = page.native_receiver
            if not node or not node.focused:
                return None
            matches = page.native_matches(query)
            if matches is True:
                return replace(page, needs_review=False)
            if node.text and matches is False:
                return None
            autocomplete = page.search_role == "autocomplete" and not typed
            if not allow_ocr or not can_ocr_search_text(node, query) or not chat.read_search_text:
                return None
            record_readback(page, ocr_fallback=True)
            if "field_ocr" not in reported:
                reason = "Android 搜索框的 text 为空" if not node.text else "Android 搜索框的读数含标签或提示词"
                steps.diagnose(reason + "，使用局部 OCR。", 0)
                reported.add("field_ocr")
            if screen is None:
                screen = device.screenshot()
            if read_ocr(screen, node, prior=prior, autocomplete=autocomplete):
                return replace(page, ocr_text=query, ocr_screen=screen, needs_review=False)

        def locate(previous=None, *, value=None, opening=False, allow_visual=False, entry_point=None):
            native_paste = typed and replace_query and isinstance(input_form, _SearchScreen) and input_form.search_role
            error = last = None
            conflict = False

            def probe():
                nonlocal error, last, conflict
                rechecking = last is not None
                error = None
                try:
                    last = native(entry_point=entry_point, allow_completion_image=False)
                except EditorConflict as exc:
                    if value is not None or exc.detail not in {EditorBlock.FIELD, EditorBlock.NULL_FIELD}:
                        raise
                    error, last = exc, None
                    return
                node = last.native_receiver
                if (not node or last.activation or (not node.focused and not opening)
                        or (previous and not typed and not same_editor(previous, node)
                            and not (last.search_role and last.editor_count == 1 and compatible_editors(previous, node)))):
                    return
                if native_paste and value == query:
                    if rechecking:
                        last = android_field(last)
                    if last.native_matches(query) is True:
                        return replace(last, needs_review=False)
                    return
                if value is None or last.value == value:
                    return last
                conflict |= bool(typed and node.showing_hint is False and last.value)

            page = changes.wait_until(probe, timeout=4.6 if opening else 1.6)
            if error:
                raise error
            if page or (last and last.activation and entry_point):
                return page or last
            if (entry_source and entry_source.measured and last and last.entry_candidates and not last.editing_page
                    and entry_source.window and _window(device, package) == entry_source.window):
                raise SearchConflict("已点击搜索入口，但等待后 Android 仍未报告搜索框，未能确认进入搜索编辑页。")
            if value == query and not typed and last and last.search_role == "autocomplete":
                return reviewed(last)
            if typed and last and last.native_receiver and input_form.native_receiver:
                current = read_field(last if native_paste else android_field(last))
                if current:
                    return current
            if native_paste:
                matches = last.native_matches(query) if last else None
                issue = "input_value_changed" if matches is False and last.native_receiver.text else "unreadable_value"
                steps.record_native_search_check(issue, input_form, last, stage="POST_PASTE_READBACK", native_text_matches=matches)
                raise SearchConflict(_READBACK_ISSUES[issue])
            if guard and allow_visual and last and value and labelled_editor_text(last.native_receiver) == value:
                return observe_page(last.native_receiver)
            if conflict:
                reason = "输入后，搜索框中的文字与指定原词不一致，已停止提交。"
                steps.update("unverified", evidence=reason)
                raise ChatHalted(reason)
            return observe_page(previous) if guard and allow_visual else None

        def dispatch(page, action, args, title, expected, effect, *, prepare=None):
            tap_form = None
            preview = None

            def validate():
                nonlocal before_text, input_form, paste_target, input_rejection, tap_form, preview
                # Reuse a frame already read for OCR. A preview alone never warrants a device capture.
                if action == "tap" and title == "点击搜索按钮" and isinstance(page, _SearchScreen):
                    preview = page.ocr_screen
                if prepare and not prepare():
                    return False
                current = page
                if isinstance(page, _SearchScreen):
                    point = (args["x"], args["y"]) if page.multi_window and action == "tap" else None
                    def current_form():
                        latest = native(entry_point=activation_point if page.activation else None, submit_point=point,
                                        require_focus=action == "text")
                        if page.window and not latest.window and latest.native_receiver:
                            latest = replace(latest, window=_window(device, package))
                        return latest
                    current = current_form()
                    if action == "tap" and page.value == query and page.button:
                        # Bind this actual click to the actionable Search button at its dispatch point.
                        if not (current.native_receiver and current.native_receiver.focused and current.button
                                and current.button.contains(args["x"], args["y"])
                                and current.multi_window == page.multi_window
                                and (typed or current.search_role == page.search_role)):
                            return False
                        current = android_field(current, submit_point=(args["x"], args["y"]))
                        current = read_field(current, prior=page if page.ocr_screen else None)
                        if not current:
                            return False
                    elif action == "text":
                        identity = compare_targets(_target(page), _target(current), after_paste=False)
                        if not current.check_issue and identity.status == TargetIdentity.AMBIGUOUS:
                            current = current_form()
                            identity = compare_targets(_target(page), _target(current), after_paste=False)
                        issue = _native_input_issue(page, current, bool(replace_query), identity)
                        if issue:
                            input_rejection = _NATIVE_INPUT_ISSUES[issue]
                            steps.record_native_search_check(issue, page, current, identity_status=identity.status)
                            return False
                        if identity.status == TargetIdentity.SAME_LOGICAL_TARGET:
                            record_match(page, current, "PRE_PASTE_TARGET_MATCH")
                    elif action == "ime_search":
                        if app_only or not current.native_receiver:
                            return False
                        current = read_field(android_field(current), allow_ocr=False)
                        if current != page:
                            return False
                    elif current != page:
                        return False
                    if current.needs_review:
                        form = observe_page(current.native_receiver) if action == "text" else visual(current.native_receiver)
                        if action == "tap" and not (current.button and current.value == query and current.button.center ==
                                (args["x"], args["y"]) and same_control(native_bounds(current.button), form.button)):
                            return False
                        if not (action == "text" and replace_query) and form.value != current.value:
                            return False
                        current = form
                if isinstance(current, VisibleForm):
                    if action == "text":
                        current = observe_page(current.native_receiver, before_dispatch=current)
                        if isinstance(current, _SearchScreen) and not replace_query and current.value != "":
                            return False
                    else:
                        current = checked_form(device, package, current, limits, remaining, steps, refresh=lambda n: visual(n, retry=n))
                if not current:
                    return False
                if refocused_window:
                    check_recipient(refocused_window, None, _window(device, package), None)
                window = current.window
                for old in (page, input_form):
                    if old:
                        if old.display_rotation is not None and current.display_rotation is not None:
                            require(old.display_rotation == current.display_rotation, "派发前设备显示方向已改变。")
                        if not window and old.window:
                            window = _window(device, package)
                        if isinstance(current, _SearchScreen) and isinstance(old, _SearchScreen):
                            # Android sometimes omits an optional token. Compare known values only.
                            if old.window and window:
                                require(old.window == window, "搜索窗口已改变。")
                            if old.connection and current.connection:
                                require(old.connection == current.connection, "系统输入接收框在复核时发生改变。")
                        else:
                            check_recipient(old.window, old.connection, window, current.connection)
                if action == "text":
                    input_form = current
                    paste_target = _target(current)
                    if page.connection and current.connection is None:
                        # Remember the earlier marker so that a later, explicitly different one vetoes submission.
                        paste_target = replace(paste_target, connection=page.connection)
                    before_text = current.native_receiver.text if current.native_receiver else None
                if action == "tap" and isinstance(current, VisibleForm):
                    tap_form = current
                return True
            sent = dispatch_input(chat.control, remaining, steps, context, effect, move=dict(action=action, args=args),
                                  target=title, expected=expected, validate=validate)
            if sent and chat.on_target and (tap_form or preview):
                chat.on_target(tap_form.screen if tap_form else preview, args["x"], args["y"],
                               tap_form.button if tap_form else native_bounds(page.button), serial=serial)
            return sent

        def tap(page, target, title, expected):
            via_frame = isinstance(page, VisibleForm)
            x, y = _center(target) if via_frame else target.center
            send = pixel_tap if via_frame or page.multi_window else native_tap
            return callable(send) and dispatch(page, "tap", dict(x=x, y=y), title, expected, partial(send, x, y))

        entry = actions[-1] if after_entry and actions else {}
        args = entry.get("move", {}).get("args", {})
        activation_point = None
        if (not focused_empty_only and callable(native_tap)
                and entry.get("purpose") == "search_entry" and entry["move"]["action"] == "tap"):
            activation_point = args["x"], args["y"]
        if entry_source and (entry_source.package != package or entry_source.point != activation_point):
            entry_source = None
        if submit_existing_only:
            page = locate(value=query)
        elif after_entry:
            page = locate(opening=bool(entry_source and entry_source.measured), entry_point=activation_point)
        else:
            page = native()
        if focused_empty_only and not (page and page.native_receiver and page.native_receiver.focused and page.value == ""):
            return result("尚未找到已聚焦且为空的搜索框。")

        if not entered and not (page and (page.native_receiver or page.editing_page)):
            # Legacy per-editor probes identify the receiver only after finding its field.
            state = None
            if callable(getattr(device, "search_editor_observation", None)):
                state = receiver(locating_entry=not submit_existing_only)[0]
            editing = state in APP_BUTTON_ONLY | {"search_keyboard_unconfirmed"} or _system_search_focus(device, package, remaining, state)
            if not editing:
                if not submit_existing_only and page and page.entry_candidates:
                    steps.record_geometry(dict(stage="SEARCH_ENTRY_CANDIDATES", source="native_search_entry",
                                               coordinate_space="android_xyxy_exclusive",
                                               **page.entry_candidates))
                if not (page and page.button and not submit_existing_only):
                    return result("系统控件树未能确认唯一搜索入口，需要从截图定位。")
                try:
                    source, _ = dispatch_entry(device, chat, steps, context, remaining, package)
                except SearchEntryConflict as exc:
                    return result(str(exc))
                if not source:
                    return result("搜索入口在点击前已变化。")
                actions[-1]["search_entry_package"] = package
                entered = True
                page = locate(opening=True)
        if page and page.native_receiver and (not page.native_receiver.focused or page.activation):
            activation = page.activation
            if not tap(page, page.native_receiver, "聚焦搜索框", "同一搜索框获得系统输入焦点。"):
                return result("聚焦前搜索框、页面搜索按钮或系统编辑器状态已改变。")
            refocused_window = page.window if activation else None
            page = locate(page.native_receiver, allow_visual=not activation)
            if not page:
                return result("已点击搜索框，尚未确认同一输入框获得焦点。", review=not activation)
            if activation == "transition" and not (replace_query and page.search_role):
                page = replace(page, needs_review=True)
        if not page or (isinstance(page, _SearchScreen) and not page.native_receiver):
            if not guard:
                return result("需要在当前页面定位搜索输入框。", review=True)
            page = observe_page()

        if isinstance(page, _SearchScreen) and page.value == query and labelled_editor_text(page.native_receiver) is None:
            before_input = False
        page = reviewed(page)
        # The reviewed editor settles the entry tap even if writing or submitting later fails.
        if on_editor_ready and page and (isinstance(page, VisibleForm) or (page.native_receiver and page.native_receiver.focused)):
            on_editor_ready()
        has_input = callable(chat.text_input) or callable(getattr(device, "type_ascii", None))
        if isinstance(page, _SearchScreen) and not (replace_query or submit_existing_only) and page.value not in {"", query}:
            if page.value and page.clear and has_input:
                if not tap(page, page.clear, "清除搜索框中的旧搜索词", "同一搜索框为空。"):
                    return result("清除旧词前搜索控件已变化。")
                page = reviewed(locate(page.native_receiver, value="", allow_visual=True))
                if not page or page.value != "":
                    return result("已点击清除搜索词，尚未确认同一搜索框已清空。")
            elif guard:
                page = observe_page(page.native_receiver)

        if isinstance(page, VisibleForm):
            expected_field_bounds = page.field

        previous = page.native_receiver
        if page.value != query:
            if not before_input:
                return result("尚未在已聚焦的搜索框确认完整搜索词。")
            if replace_query:
                title, send = "全选并粘贴搜索词", partial(replace_query, query)
            elif page.value != "":
                require(not isinstance(page, VisibleForm), "无法确认搜索框为空或仅显示推荐占位词。")
                return result("需要核对搜索框中的已有内容。", review=True)
            elif has_input:
                move = TextInput(action="text", args=TextArgs(text=query))
                title, send = "输入搜索词", partial(apply_move, device, move, chat, serial)
            else:
                return result("当前设备缺少文字输入通道。")
            typed = dispatch(page, "text", dict(text=query), title, "在同一搜索框读回完整原词。", send)
            if not typed:
                return result(input_rejection or "输入前搜索框状态已改变。")

        before_input = False
        if typed or (isinstance(page, VisibleForm) and page.before_input):
            steps.update("verifying", observation="读取同一搜索框的实际文字。", evidence="")
            started = monotonic()
            target_node = input_form.native_receiver if typed else previous
            page = reviewed(locate(target_node, value=query, allow_visual=True))
            if not page:
                return result("尚未在同一搜索框中确认完整搜索词。")
            if isinstance(page, _SearchScreen) and not page.ocr_screen and page.native_matches(query) is True:
                steps.diagnose("已从 Android 搜索框直接读回完整原词。", monotonic() - started)
        require(page.value == query, "未在搜索框中读到完整原词，已停止提交。")
        present = True
        context.setdefault("tool_evidence", []).append(dict(
            number=steps.current["number"], action="text", package=package, evidence="已在搜索框中读回完整原词。"))
        # Publish the successful readback separately from the later submit receipt.
        steps.update("verifying", search_input="typed" if typed else "existing",
                     observation="已核对搜索词，正在定位提交方式。", evidence="")
        expected = "目标应用显示原词的结果列表或明确的空结果页。"
        if isinstance(page, _SearchScreen) and not (page.button and callable(pixel_tap if page.multi_window else native_tap)):
            # The same active-window read can prove both the literal text and
            # the result list. Do not wait for a key or submit a second search.
            if page.live_result and not page.ocr_screen and page.native_matches(query) is True:
                return result(page.live_result, live_results=True, native_evidence=page.live_result)
            prepare = getattr(device, "prepare_bound_ime_search", None)
            args = (package, query, page.native_receiver)
            if not prepare and not expected_field_bounds:
                prepare, args = getattr(device, "prepare_ime_search", None), (package, query)
            send_key = None

            def bind_key():
                nonlocal send_key
                send_key = changes.wait_until(partial(prepare, *args), timeout=1.5)
                return callable(send_key)
            if callable(prepare) and not app_only and not page.ocr_screen and dispatch(
                    page, "ime_search", {}, "使用键盘搜索", expected, lambda: send_key(), prepare=bind_key):
                return result("已通过键盘提交搜索，等待核验结果页。", submitted=True)
            if proof := native_search_result(device, package, query, remaining):
                return result("已确认完整搜索词，原生界面已显示实时搜索结果。", live_results=True, native_evidence=proof)
            if not guard:
                return result("已确认完整搜索词，当前没有可确定的搜索提交控件。")
            trusted = bool(typed and input_form.native_receiver and not page.needs_review
                           and page.native_matches(query) is True)
            submit_only = trusted or bool(page.ocr_screen)
            page = visual(page.native_receiver, submit_only=submit_only, readback_page=page if submit_only else None)
        require(page.value == query, "未在同一搜索框中读到完整原词，已停止提交。")
        if isinstance(page, VisibleForm) and page.no_submit_control:
            return result("已确认完整搜索词，未发现提交按钮，按实时搜索核验结果页。", live_results=True)
        require(page.button, "未能定位可用的搜索提交按钮。")
        if not tap(page, page.button, "点击搜索按钮", expected):
            return result("搜索提交按钮或搜索框在提交前已变化。")
        return result("已提交搜索，等待核验结果页。", submitted=True)


class SearchSkill:
    """Thin linear orchestration skill for in-app search: entry -> reliable input -> submit -> verify."""

    name = "search"

    move = Search
    description = ("在前台应用内自动打开搜索入口、输入并提交，无需预先点击。query 必须是 goal 明确要求的逐字原词，不含后续任务。"
                   "app_name 用指定的应用名，当前应用填 null。单独调用本技能时目标应用须已在前台。"
                   "仅填写、不提交、条件未满足、敏感输入或授权不明时禁止调用。不得从历史或画面取词。")

    def __init__(self, ctx: SkillContext, apps, policy: SafetyPolicy):
        self.apps, self.policy = apps, policy
        self.goal = ctx.chat.goal
        self.enabled = callable(getattr(ctx.device, "read_ui_tree", None)) and not any(
            rule.strip() for rule in ctx.context["extra_forbidden"])
        self.submitted: set[tuple[str, str]] = set()

    def bind(self, args: SearchArgs, source: str | None) -> dict:
        name, query = args.app_name, args.query
        if query not in self.goal or (name and name not in self.goal):
            raise SkillRejected("搜索工具无法按本次指令绑定应用和关键词。")
        package = self.apps.expected_package(name) if name else source
        if not package or package != source or (package, query) in self.submitted:
            raise SkillRejected("未确认待搜索的目标应用在前台，或该搜索已经提交。")
        return dict(package=package, query=query)

    def run(self, ctx: SkillContext, *, package: str, query: str) -> SkillResult:
        grounding = Grounding(policy=self.policy)
        after_entry = False
        entry_source = retry_entry_source = entry_receipt = entry_frame_id = None

        def record_entry_effect(effect: str, evidence: str):
            nonlocal entry_receipt, entry_frame_id
            if entry_receipt:
                row = entry_receipt
                ctx.steps.emit({**row, "effect": effect, "receipt": row["evidence"], "evidence": evidence})
                if entry_frame_id:
                    ctx.steps.record_geometry(
                        dict(
                            stage="SEARCH_ENTRY_EFFECT",
                            source="search_execution",
                            source_review_frame_id=entry_frame_id,
                            effect=effect,
                        )
                    )
                    entry_frame_id = None
                entry_receipt = None

        def retry_unchanged_entry(prior):
            nonlocal retry_entry_source
            if (
                not prior
                or not prior.control
                or not prior.window
                or prior.page_signature is None
                or self.apps.current_package() != prior.package
            ):
                return False
            window = ctx.device.foreground_window(prior.package)
            if window != prior.window:
                return False
            try:
                current = search_entry_source(
                    ctx.device,
                    prior.package,
                    prior.point,
                    window,
                    ctx.remaining,
                    bounds=native_bounds(prior.control),
                )
            except SearchEntryConflict:
                return False
            if current != prior:
                return False
            record_entry_effect("mismatch", "复查时原窗口仍显示同一入口，尚未进入编辑页。")
            if retry_entry_source is not None or ctx.limits.max_replans < 1:
                raise ChatHalted("设备已接收点击，但仍显示原搜索入口，未打开搜索编辑页。")
            retry_entry_source = prior
            reason = "点击后仍显示原页面的同一搜索入口，尚未进入编辑页。"
            ctx.steps.update("unverified", evidence=reason)
            ctx.context["feedback"] = reason + "请根据新截图重新定位该入口。"
            return True

        number = ctx.steps.current["number"]
        # Expose only the original instruction span in public progress events.
        start = self.goal.index(query)
        span = [start, start + len(query)]
        while True:
            ctx.remaining()
            ctx.context["stage"] = "search_editor" if after_entry else "search"
            ctx.steps.update("reviewing", action="search", title="搜索关键词", expected="显示指定关键词的搜索结果页。",
                             query_span=span)
            if self.apps.current_package() != package:
                reason = "未能确认目标应用仍在前台，已停止搜索。"
                ctx.steps.update("unverified", evidence=reason)
                raise ChatHalted(reason)
            current_entry, entry_source = entry_source, None
            action_count = len(ctx.context.get("actions", []))
            try:
                outcome = run_search(
                    ctx.device,
                    package=package,
                    query=query,
                    chat=ctx.chat,
                    context=ctx.context,
                    steps=ctx.steps,
                    remaining=ctx.remaining,
                    serial=ctx.serial,
                    guard=ctx.guard,
                    limits=ctx.limits,
                    after_entry=after_entry,
                    changes=ctx.changes,
                    entry_source=current_entry if after_entry else None,
                    on_editor_ready=partial(record_entry_effect, "matched", "已进入目标应用的搜索编辑页。") if after_entry else None,
                )
            except EditorConflict as exc:
                if after_entry and len(ctx.context.get("actions", [])) == action_count and exc.detail is EditorBlock.NULL_FIELD:
                    if not retry_unchanged_entry(current_entry):
                        record_entry_effect("unclear", "点击后 Android 仍未报告接收文字的输入框。")
                        reason = "已点击搜索入口，但 Android 仍未报告接收文字的输入框，尚未确认进入搜索编辑页。"
                        ctx.steps.update("unverified", evidence=reason)
                        raise ChatHalted(reason) from exc
                else:
                    raise
            else:
                if outcome.dispatched:
                    ctx.context.pop("pending_observation", None)
                ctx.context["feedback"] = outcome.evidence
                if outcome.submitted or outcome.live_results:
                    break
                if outcome.query_entered or after_entry or outcome.dispatched:
                    ctx.steps.update("unverified", evidence=outcome.evidence)
                    raise ChatHalted(outcome.evidence)
                ctx.steps.update("skipped", evidence=outcome.evidence)

            loc = grounding.locate_search_entry(ctx, package=package, query=query, apps=self.apps,
                                                 retry_entry_source=retry_entry_source, step_number=number)
            if loc.status == "stopped":
                return SkillResult(status="stopped", reason=loc.reason)
            after_entry = True
            entry_source, entry_frame_id, entry_receipt = loc.entry_source, loc.entry_frame_id, loc.entry_receipt
            number = ctx.steps.current["number"] + 1
            if number > ctx.limits.max_steps:
                raise ChatHalted("操作已达到本次步数上限。")
            ctx.steps.begin(number)

        return self.verify_result(ctx, package, query, outcome.evidence, outcome.native_evidence)

    def verify_result(self, ctx, package, query, receipt, native_evidence=None):
        """Share submission history and result checks with a bound keyboard search."""
        self.submitted.add((package, query))
        ctx.steps.update("executed", evidence=receipt)
        ctx.context["stage"] = "search_results"
        ctx.steps.update("verifying", result_source="native", observation="")
        evidence = native_evidence or ctx.changes.wait_until(
            partial(native_search_result, ctx.device, package, query, ctx.remaining),
            timeout=min(3.0, ctx.limits.settle_seconds),
        )
        if evidence:
            ctx.steps.update("verified", evidence=evidence, effect="matched")
        else:
            ctx.steps.update("verifying", result_source="visual")
            check = GoalCheck(
                success_criteria="目标应用已显示原词的结果列表或明确的空结果页。输入框、历史或联想词不足以确认完成。",
                candidate_answer="已完成搜索并显示结果页。",
                foreground_app=package,
            )
            result = ctx.verify_goal(check, package=package, dispatched=True,
                                     skill_call=dict(name=self.name, query=query), on_ready=ctx.chat.on_search_result)
            if not result:
                raise ChatHalted("未能确认搜索结果页。")
            evidence = result["reason"]
        return SkillResult("success", evidence, data=dict(package=package, page="search_results", query=query))
