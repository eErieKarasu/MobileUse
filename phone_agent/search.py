"""Run an authorized search using native controls and independently reviewed form evidence."""
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
from time import monotonic
from typing import Literal
import re

from mobile.ime import EditorBlock
from mobile.ui_tree import UiNode
from perception.screenshot import Screenshot
from perception.text import padded_text_bounds
from perception.types import Box
from phone_agent.actions import apply_move, read_device
from phone_agent.changes import watch_changes
from phone_agent.control import ChatHalted
from phone_agent.decisions import TextArgs, TextInput
from phone_agent.search_intent import valid_search_query
from phone_agent.search_region import accepts_editor, search_region
from phone_agent.search_visual import (
    APP_BUTTON_ONLY, EditorConflict, FocusReviewBudget, FocusReviewTimeout, GeometryConflict, ReadbackConflict, SearchConflict, VisibleForm,
    _center, _contains, _window, adjacent_button, can_ocr_search_text, check_recipient, checked_form,
    editor_snapshot, editor_status, focused_editor, has_query_completion, inspect_form, labelled_editor_text,
    native_bounds, native_editor_value, same_control, same_editor, require, search_tree, searched_field_role,
)
from phone_agent.steps import dispatch_input, search_entry_proposal
from phone_agent.target_identity import TargetFingerprint, TargetIdentity, compare_targets, compatible_editors
from phone_agent.ui_actions import SensitiveScreen, _current_tree
from phone_agent.ui_evidence import (
    _SENSITIVE_ACTION, _in_webview, _under, bind_tap, simple_labels, unique_node, usable_point,
)
from phone_agent.xhs_entry import XHS_PACKAGE, measure_search_entry
from settings import Limits


@dataclass(frozen=True)
class SearchResult:
    submitted: bool
    evidence: str
    dispatched: bool
    text_dispatched: bool
    query_present: bool
    entry_opened: bool = False
    needs_editor_review: bool = False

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
    entry_region: dict | None = field(default=None, compare=False, repr=False)
    entry_candidates: dict | None = field(default=None, compare=False, repr=False)
    read_source: str = field(default="active_window", compare=False)
    bound_search_paste: bool = field(default=False, compare=False)

    @property
    def labelled_body(self):
        """Xiaohongshu prefixes the entered text in a bound field with an explicitly empty hint."""
        node = self.native_receiver
        if (self.bound_search_paste and node and node.package == XHS_PACKAGE and node.focused
                and node.hint_present and node.hint == "" and node.showing_hint is not True
                and node.text.startswith("搜索, ")):
            return node.text.removeprefix("搜索, ")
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
_CLEAR_LABELS = {"清除搜索词", "清除搜索内容", "清空搜索框", "清除查询文字", "清除查询内容", "清除查询",
                 "清除文字", "清除文本", "Clear query", "Clear search", "Clear search text", "Clear text"}
_CLEAR_IDS = {"search_close_btn", "search_clear", "search_clear_btn", "search_clear_button",
              "clear_search", "clear_search_btn", "clear_query", "clear_query_button", "text_input_end_icon"}
_SUBMIT_IDS = {"search_submit_button", "search_submit_btn", "search_go_btn"}
_SUBMIT_LABELS = {"Submit query", "提交查询", "提交搜索", "执行搜索"}
_ENTRY_IDS = {"open_search", "action_open_search", "open_search_button", "search_entry",
              "search_entry_button", "nav_search", "home_search", "home_search_icon"}
_ENTRY_LABELS = {"打开搜索", "进入搜索", "Open search"}
_EDITOR_HEADINGS = {"搜索历史", "历史搜索", "最近搜索", "搜索建议", "猜你想搜", "Search history",
                    "Recent searches", "Suggested searches"}


@dataclass(frozen=True)
class SearchEntrySource:
    package: str
    point: tuple[int, int]
    window: bytes | None
    navigation_control: bool
    control: UiNode | None = field(default=None, repr=False)
    page_signature: int | None = field(default=None, repr=False)


def _entry_page_signature(tree, control):
    """Require two disjoint landmarks outside the entry before comparing pages."""
    left, top, right, bottom = control.bounds
    landmarks = tuple(n for n in tree.nodes if (n.text or n.description) and not (_under(n, control) or _under(control, n))
                      and (n.bounds[2] <= left or n.bounds[0] >= right or n.bounds[3] <= top or n.bounds[1] >= bottom))
    if landmarks:
        lefts, tops, rights, bottoms = zip(*(node.bounds for node in landmarks))
        if min(rights) <= max(lefts) or min(bottoms) <= max(tops):
            return hash(landmarks)


class SearchEntryConflict(ChatHalted):
    """Android identified a different action at a proposed search-entry tap."""

    def __init__(self, reason, *, evidence=None):
        super().__init__(reason)
        self.evidence = evidence or {}

    @classmethod
    def obstruction(cls, evidence):
        reasons = {"system_bar": "位于系统栏", "outside_app_window": "落在应用可见区域之外",
                   "covered_by_window": "被其他窗口覆盖", "different_focused_window": "没有对应的前台应用窗口"}
        x, y = evidence["point"]
        reason = reasons[evidence["failure_reason"]]
        detail = ""
        if evidence.get("bounds"):
            left, top, right, bottom = evidence["bounds"]
            detail = f"，安卓报告的区域从 ({left}, {top}) 到 ({right}, {bottom})"
        return cls(f"搜索入口点击点 ({x}, {y}) {reason}{detail}，需在应用内重新定位。", evidence=evidence)


def _conflicting_action(node, *, entry=False):
    name = node.resource_id.rsplit("/", 1)[-1]
    words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).replace("_", " ").casefold()
    if entry:
        return _SENSITIVE_ACTION.search(words) or re.search(r"\b(?:close|cancel|chat)\b|关闭|取消|清除|清空", words)
    return _SENSITIVE_ACTION.search(re.sub(r"\bsubmit\b", "", words)) or re.search(r"clear|close|cancel|chat|清除|清空", words)


def _entry_action_label(label):
    label = re.sub(r"[,，\s]*(?:按钮|\bbutton)$", "", label.strip(), flags=re.I).strip()
    return (_SENSITIVE_ACTION.fullmatch(label) or label in _CLEAR_LABELS | _SUBMIT_LABELS
            or label.casefold() in {"关闭", "取消", "清除", "close", "cancel"})


def _check_entry_points(device, package, points, region, remaining):
    if region:
        for x, y in points:
            area = region["bounds"]
            outside = area and not (area[0] <= x <= area[2] and area[1] <= y <= area[3])
            bar = next((b for b in region["excluded"] if b[0] <= x <= b[2] and b[1] <= y <= b[3]), None)
            if outside or bar:
                evidence = dict(source=region["source"], failure_reason="system_bar" if bar else "outside_app_window",
                                point=[x, y], bounds=bar or area, coordinate_space=region["coordinate_space"])
                raise SearchEntryConflict.obstruction(evidence)
    observe = getattr(device, "search_entry_obstruction", None)
    if callable(observe):
        remaining()
        obstruction = observe(package, points)
        remaining()
        if obstruction:
            raise SearchEntryConflict.obstruction(obstruction)


def search_entry_source(device, package, point, window, remaining, *, bounds=None):
    tree, _ = _current_tree(device, remaining, expected_package=package)
    nodes = tree.nodes if tree and tree.sole_package == package else ()
    controls = {n.path: n for n in nodes if n.enabled and (n.clickable or n.checkable)}
    editing = any(n.class_name == "android.widget.EditText" for n in nodes)
    control = unique_node(n for n in controls.values() if n.clickable and not n.checkable
                          and same_control(bounds, native_bounds(n)) and _contains(bounds, n.center)
                          and usable_point(tree, n)) if bounds and not editing else None
    points = (point, control.center) if control else (point,)
    _check_entry_points(device, package, points, search_region(tree, package), remaining)
    _check_entry_actions(nodes, controls, points, bounds)
    if control:
        return SearchEntrySource(package, control.center, window, True, control, _entry_page_signature(tree, control))
    navigation = not editing and any(n.clickable and usable_point(tree, n, point) for n in controls.values())
    return SearchEntrySource(package, point, window, navigation)


def _check_entry_actions(nodes, controls, points, bounds=None, *, all_owned=False):
    hit = {p for p, n in controls.items() if any(n.contains(*xy) for xy in points)}
    for node in nodes:
        # A passive label belongs to its nearest actionable ancestor.
        path = node.path
        while path and path not in controls:
            path = path[:-1]
        if not node.enabled or path not in hit:
            continue
        if not all_owned and not (any(node.contains(*xy) for xy in points) or same_control(bounds, native_bounds(controls[path]))):
            continue
        if (node.checkable or node.class_name in {"android.widget.CheckBox", "android.widget.RadioButton", "android.widget.Switch"}
                or _conflicting_action(node, entry=True) or (node.class_name != "android.widget.EditText"
                and any(_entry_action_label(label) for label in (node.text, node.description)))):
            raise SearchEntryConflict("Android 显示待点击位置用于其他操作，需重新定位搜索入口。")


def _identified(node, ids, labels):
    return node.resource_id.rsplit("/", 1)[-1].lower() in ids or bool(labels.intersection((node.text, node.description)))


def _xhs_native_entry(tree, evidence):
    rows = evidence["android_candidates"] = []
    if not tree or tree.sole_package != XHS_PACKAGE:
        evidence["android_selection"] = "tree_unavailable" if not tree else "different_or_mixed_packages"
        return None
    nodes = tree.nodes
    labels = {label for n in nodes for label in (n.text, n.description) if label}
    feed = "发现" in labels and bool({"首页", "关注", "视频"} & labels)
    editing = any(n.class_name == "android.widget.EditText" or _identified(n, _SUBMIT_IDS, _SUBMIT_LABELS)
                  for n in nodes) or bool(labels & _EDITOR_HEADINGS)
    owners = {n.path: n for n in nodes if n.clickable or n.checkable}
    named = set()
    for n in nodes:
        on_feed = feed and _identified(n, {"search", "search_bar", "search_icon"}, {"搜索", "Search"})
        if not (_identified(n, _ENTRY_IDS, _ENTRY_LABELS) or on_feed):
            continue
        path = n.path
        while path and path not in owners:
            path = path[:-1]
        if path and (n.enabled or path == n.path):
            named.add(path)
        elif not path:
            rows.append(dict(bounds=list(n.bounds), reason="no_clickable_owner"))

    eligible = []
    for path, n in owners.items():
        reason = "eligible"
        if path not in named:
            reason = "no_search_identity"
        elif editing:
            reason = "already_on_search_page"
        elif not n.enabled or not n.clickable or n.checkable:
            reason = "not_enabled_clickable_entry"
        elif not usable_point(tree, n):
            reason = "center_unavailable"
        elif any(child.checkable or _conflicting_action(child, entry=True)
                 or any(_entry_action_label(label) for label in (child.text, child.description))
                 for child in nodes if _under(child, n)):
            reason = "contains_other_action"
        else:
            eligible.append(n)
        rows.append(dict(bounds=list(n.bounds), reason=reason))
    control = unique_node(eligible)
    selection = "selected" if control else "ambiguous" if eligible else "no_eligible_candidate"
    evidence["android_selection"] = "already_on_search_page" if editing else selection
    for row in rows:
        if row["reason"] == "eligible":
            row["reason"] = selection
    return control


def dispatch_xhs_entry(device, chat, steps, context, remaining, *, reference=None, plan=None, window=None, max_age=None):
    """Select the actual recipient while dispatch is pending, so the receipt uses the same point as the tap."""
    evidence = dict(stage="SEARCH_ENTRY", source="native_search_entry", android_entry_rect=None,
                    coordinate_space="original_pixel_xyxy_inclusive", android_candidate_space="android_xyxy_exclusive")
    hint = None
    if plan:
        reply, decision = plan
        hint = decision.target_bounds
        evidence.update(search_entry_proposal(reply, decision))
    args = {}
    source = frame = bounds = None

    def resolve():
        nonlocal source, frame, bounds
        tree, _ = _current_tree(device, remaining, expected_package=XHS_PACKAGE)
        control = _xhs_native_entry(tree, evidence)
        current_window = _window(device, XHS_PACKAGE)
        if not control and hint is not None:
            if evidence["android_selection"] == "already_on_search_page":
                raise SearchEntryConflict("Android 已读到搜索编辑页，已停止入口点击。")
            if window is not None and current_window != window:
                raise SearchEntryConflict("定位后应用窗口发生变化，已停止入口点击。")
            evidence["source"] = "local_search_entry"
            frame = device.screenshot()
            if (reference.width, reference.height) != (frame.width, frame.height):
                raise SearchEntryConflict("屏幕尺寸发生变化，未点击搜索入口。")
            bounds = measure_search_entry(frame, hint)
            if bounds:
                evidence["local_entry_rect"] = list(bounds.model_dump().values())
            # Android may publish the toolbar while the image is being measured.
            evidence["android_before_local"] = dict(selection=evidence["android_selection"],
                                                    candidates=evidence["android_candidates"])
            tree, _ = _current_tree(device, remaining, expected_package=XHS_PACKAGE)
            control = _xhs_native_entry(tree, evidence)
        if control:
            if frame:
                current_window = _window(device, XHS_PACKAGE)
            bounds, point = native_bounds(control), control.center
            evidence.update(source="native_search_entry", android_entry_rect=list(bounds.model_dump().values()))
        elif hint is None:
            return False
        elif evidence["android_selection"] == "already_on_search_page" or bounds is None:
            raise SearchEntryConflict("派发前未能确定唯一搜索入口，未执行点击。")
        else:
            point = ((bounds.left + bounds.right + 1) // 2, (bounds.top + bounds.bottom + 1) // 2)
            for candidate in evidence["android_candidates"]:
                if candidate["reason"] in {"not_enabled_clickable_entry", "center_unavailable", "contains_other_action"}:
                    left, top, right, bottom = candidate["bounds"]
                    if left <= point[0] < right and top <= point[1] < bottom:
                        raise SearchEntryConflict("Android 显示该入口不可点击或与其他操作重叠。")
        nodes = tree.nodes if tree and tree.sole_package == XHS_PACKAGE else ()
        controls = {n.path: n for n in nodes if n.enabled and (n.clickable or n.checkable)}
        # Check actions owned by the Android controls at the final point, without consulting the visual box.
        _check_entry_actions(nodes, controls, (point,), all_owned=True)
        _check_entry_points(device, XHS_PACKAGE, (point,), search_region(tree, XHS_PACKAGE), remaining)
        if (read_device(device, "foreground_package", remaining) != XHS_PACKAGE
                or (current_window and _window(device, XHS_PACKAGE) != current_window)):
            raise SearchEntryConflict("派发前搜索入口所在窗口已改变。")
        if not control and max_age is not None and monotonic() - frame.captured_at > max_age:
            raise SearchEntryConflict("本地搜索入口截图已过期。")
        args.update(x=point[0], y=point[1])
        navigation = bool(control) or any(n.clickable and usable_point(tree, n, point) for n in controls.values())
        source = SearchEntrySource(XHS_PACKAGE, point, current_window, navigation, control)
        return True

    def send():
        tap = getattr(device, "tap_ui_target", None) if source.control else None
        (tap or device.tap)(args["x"], args["y"])

    try:
        sent = dispatch_input(chat.control, remaining, steps, context, send, move=dict(action="tap", args=args),
                              target="打开搜索入口", purpose="search_entry", expected="出现目标应用的搜索编辑框。",
                              validate=resolve)
        evidence["review_outcome"] = "dispatched" if sent else "unconfirmed"
        if sent:
            evidence["dispatch_point"] = list(source.point)
    except ChatHalted as exc:
        evidence.update(review_outcome="rejected", failure_reason=str(exc))
        if isinstance(exc, SearchEntryConflict) and exc.evidence:
            evidence["window_evidence"] = exc.evidence
        raise
    finally:
        steps.record_geometry(evidence, screen=reference, model_input=reference, review_screen=frame)
    if sent and frame and chat.on_target:
        chat.on_target(frame, *source.point, bounds, serial=getattr(getattr(device, "adb", None), "serial", None))
    return source, evidence.get("frame_id")


def _named_buttons(tree, ids, labels, *, submit=False):
    classes = {"android.widget.Button", "android.widget.ImageButton", "android.widget.TextView"}
    return (n for n in tree.nodes if n.enabled and n.clickable and _identified(n, ids, labels)
            and (not submit or n.class_name in classes) and not _conflicting_action(n) and usable_point(tree, n)
            and simple_labels(tree, n, labels | {"", "搜索", "Search"}))


def _screen_without_editor(tree):
    if tree.sole_package == XHS_PACKAGE:
        evidence = {}
        entry = _xhs_native_entry(tree, evidence)
        return _SearchScreen(None, entry, editing_page=evidence["android_selection"] == "already_on_search_page",
                             entry_candidates=evidence)
    entries = list(_named_buttons(tree, _ENTRY_IDS, _ENTRY_LABELS))
    headings = {text for n in tree.nodes if not n.clickable for text in (n.text, n.description)} & _EDITOR_HEADINGS
    submit = any(_identified(n, _SUBMIT_IDS, _SUBMIT_LABELS) for n in tree.nodes)
    search = any(n.enabled and n.clickable and {n.text, n.description} & {"搜索", "Search"} for n in tree.nodes)
    if submit or (headings and (entries or search or len(headings) > 1)):
        return _SearchScreen(None, None, editing_page=True)
    button = unique_node(entries)
    return _SearchScreen(None, button, entry_region=search_region(tree, tree.sole_package) if button else None)


def _clear_query_button(tree, package, editor):
    labels = {label for node in tree.nodes for label in (node.text, node.description)} & _CLEAR_LABELS
    bound = (bind_tap(tree, package, label) for label in labels)
    return unique_node(t.node for t in bound if t and t.node.resource_id.rsplit("/", 1)[-1] in _CLEAR_IDS
                       and editor.path[:-1] and t.node.path[:-1] == editor.path[:-1]
                       and simple_labels(tree, t.node, _CLEAR_LABELS | {""}))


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


def _submit_button(tree, package, editor, app_button_only):
    bound = (bind_tap(tree, package, label) for label in ("搜索", "Search"))
    buttons = [t.node for t in bound if t and t.locally_actionable and not _conflicting_action(t.node)]
    if editor.focused:
        buttons.extend(_named_buttons(tree, _SUBMIT_IDS, _SUBMIT_LABELS, submit=True))
    button = unique_node(buttons)
    if not button or _under(button, editor) or _under(editor, button):
        return None
    if app_button_only and not _in_search_row(tree, editor, button):
        return None
    return button


def _in_search_row(tree, editor, button):
    labels = (label.strip().casefold() for n in tree.nodes if _under(n, button) for label in (n.text, n.description))
    return adjacent_button(native_bounds(editor), native_bounds(button)) and bool({"搜索", "搜尋", "search"}.intersection(labels))


def _has_search_heading(tree, editor):
    """A passive heading below the form, separate from query text and suggestion chips."""
    for node in tree.nodes:
        if (not node.enabled or node.clickable or node.class_name not in {"android.widget.TextView", "android.view.View"}
                or node.bounds[1] < editor.bounds[3]
                or not _EDITOR_HEADINGS.intersection((node.text, node.description))):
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


_READBACK_ISSUES = {
    "ambiguous_editor": "粘贴后无法唯一确认原搜索框，已停止提交。",
    "input_focus_lost": "粘贴后未能读到可用且聚焦的原生编辑框，已停止提交。",
    "window_changed": "粘贴后无法确认原来的搜索窗口，已停止提交。",
    "connection_changed": "粘贴后无法确认原输入接收框的系统连接，已停止提交。",
    "rotation_changed": "粘贴后无法确认原来的屏幕方向，已停止提交。",
    "receiver_changed": "粘贴后读到了聚焦的编辑框，但无法确认它与粘贴前的搜索框相同，已停止提交。",
    "input_value_changed": "已重新确认原搜索框，框内正文与完整原词不一致，已停止提交。",
    "unreadable_value": "已重新确认原搜索框，但未能读回完整原词，已停止提交。",
}


def _query_matches(node, query):
    if not node or node.showing_hint is True or native_editor_value(node) is None or labelled_editor_text(node) is not None:
        return None
    if node.text or node.showing_hint is False:
        return node.text == query
    return None


def native_search_result(device, package, query, remaining):
    """Use the app's own result-list semantics when exposed after a confirmed submission."""
    tree, _ = _current_tree(device, remaining, expected_package=package)
    if not tree or tree.sole_package != package:
        return None
    field = unique_node(n for n in tree.nodes if n.class_name == "android.widget.EditText"
                        and searched_field_role(tree, n) == "search")
    if not field or _query_matches(field, query) is not True:
        return None
    for node in tree.nodes:
        if (node.class_name not in {"android.widget.ListView", "android.widget.GridView", "androidx.recyclerview.widget.RecyclerView"}
                or node.description.casefold() not in {"搜索结果", "search results"}):
            continue
        for row in tree.nodes:
            if not row.enabled or row == node or not _under(row, node):
                continue
            if row.resource_id.rsplit("/", 1)[-1] == "search_result_item" and (row.text or row.description):
                return "已在目标应用确认原词和搜索结果列表。"
            if not row.clickable and row.text in {"暂无搜索结果", "未找到相关结果", "No results found"}:
                return "已在目标应用确认原词和空结果页。"
    return None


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
        return _SearchScreen(None, None, editing_page=True) if multi else _screen_without_editor(tree)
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
        button = _submit_button(tree, package, editor, True)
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
            button = _submit_button(tree, package, editor, contextual or restricted or state == "search_keyboard_unconfirmed")
        if button and not _identified(button, _ENTRY_IDS, _ENTRY_LABELS):
            if populated and _in_search_row(tree, editor, button) and (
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
                         editor_count=sum(n.class_name == "android.widget.EditText" for n in tree.nodes),
                         read_source="focused_app_window" if multi else "active_window")


def run_search(device, *, package, query, chat, context, steps, remaining, serial, guard=None, limits=None,
               after_entry=False, entry_source=None, focused_empty_only=False, submit_existing_only=False,
               expected_field_bounds=None, changes=None):
    """Bind each search operation to the current editor and record its receipt once."""
    actions = context.setdefault("actions", [])
    start = len(actions)
    entered, typed, present = after_entry, False, False

    def result(reason, *, submitted=False, review=False):
        return SearchResult(submitted, reason, len(actions) > start, typed, present, entered, review)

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

    def record_match(before, after, stage, *, text_matches=None):
        if stage not in reported:
            steps.record_native_search_check(None, before, after, stage=stage,
                                             identity_status=TargetIdentity.SAME_LOGICAL_TARGET,
                                             native_text_matches=text_matches)
            reported.add(stage)

    def record_readback(page, *, ocr_fallback=False):
        node = page.native_receiver
        if not chat.on_search_readback or not node or not node.focused or node.password is not False or node.package != package:
            return
        matches = page.native_matches(query)
        if node.showing_hint is True:
            reason = "showing_hint"
        elif not node.text:
            reason = "empty_text" if node.text_present else "missing_text"
        elif native_editor_value(node) is None:
            reason = "text_equals_hint"
        elif page.labelled_body is not None:
            reason = "labelled_text_match" if matches else "labelled_text_mismatch"
        elif matches is None:
            reason = "labelled_text"
        else:
            reason = "exact_match" if matches else "text_mismatch"
        written = chat.on_search_readback(dict(
            stage="POST_PASTE_READBACK" if typed else "EXISTING_QUERY_READBACK", source=page.read_source,
            event="ocr_fallback" if ocr_fallback else "android_read", package=package,
            text=node.text if node.text_present else None, hint=node.hint if node.hint_present else None,
            showing_hint=node.showing_hint, native_text_matches=matches, reason=reason))
        if written is False and "readback_log_error" not in reported:
            steps.diagnose("本地 Android 搜索框原文日志未写入。", 0)
            reported.add("readback_log_error")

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
                    if before_dispatch and isinstance(exc, GeometryConflict) and receiver_at_review is None:
                        return None
                    for previous in (receiver_at_review, node):
                        require(not previous or same_editor(previous, field), "复核期间原生输入接收框已改变。")
                    window = current.window or (_window(device, package) if prior_window else None)
                    check_recipient(prior_window, prior_connection, window, current.connection)
                    if prior_rotation is not None:
                        require(current.display_rotation == prior_rotation, "复核期间无法确认屏幕方向保持一致。")
                    if isinstance(exc, GeometryConflict) and exc.geometry.get("native_outside_candidate_region"):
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
            if not autocomplete and not can_ocr_search_text(node, query):
                return False
            if prior and prior.native_receiver.bounds == node.bounds:
                old = prior.ocr_screen
                same_size = (screen.width, screen.height) == (old.width, old.height)
                same_crop = same_size and old.fingerprint == screen.fingerprint
                if same_size and not same_crop:
                    left, top, right, bottom = node.bounds
                    field = Box(left=left, top=top, right=right, bottom=bottom)
                    if field.fits(screen.width, screen.height):
                        crop = padded_text_bounds(screen, field)
                        same_crop = screen.image().crop(crop).tobytes() == old.image().crop(crop).tobytes()
                if same_crop:
                    require(monotonic() - screen.captured_at <= limits.max_observation_age_seconds, "本地读回截图已过期。")
                    return True
            options = {"populated_autocomplete": True} if autocomplete else {}
            evidence = dict(source="local_ocr", stage="EXISTING_QUERY_READBACK" if autocomplete else "POST_PASTE_VERIFICATION",
                            coordinate_space="original_pixel_xyxy_exclusive", android_input_rect=list(node.bounds))
            span = chat.read_search_text(screen, native_bounds(node), remaining(), record_geometry=evidence.update, **options)
            remaining()
            if span is None or span.text != query:
                evidence.update(failure_reason="ocr_unreadable" if span is None else "ocr_text_mismatch",
                                expected_length=len(query), observed_length=len(span.text) if span else None)
            steps.record_geometry(evidence, screen=screen)
            if span is None:
                return False
            require(monotonic() - screen.captured_at <= limits.max_observation_age_seconds, "本地读回截图已过期。")
            if span.text != query:
                raise ReadbackConflict(f"本地 OCR 读回 {len(span.text)} 个字符，目标 {len(query)} 个。文字与指定原词不一致，已停止提交。")
            return True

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
                        button = _submit_button(tree, package, field, app_only)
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
            if package == XHS_PACKAGE and (opening or entry_point) and last and last.entry_candidates and not last.editing_page:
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

        def dispatch(page, action, args, title, expected, effect, *, prepare=None, opening_entry=False):
            def validate():
                nonlocal before_text, input_form, paste_target, input_rejection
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
                for old in (page, input_form):
                    if old:
                        if old.display_rotation is not None and current.display_rotation is not None:
                            require(old.display_rotation == current.display_rotation, "派发前设备显示方向已改变。")
                        window = current.window or (_window(device, package) if old.window else None)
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
                if opening_entry:
                    _check_entry_points(device, package, (current.button.center,), current.entry_region, remaining)
                return True
            return dispatch_input(chat.control, remaining, steps, context, effect, move=dict(action=action, args=args),
                                  target=title, expected=expected, validate=validate)

        def tap(page, target, title, expected, *, opening_entry=False):
            via_frame = isinstance(page, VisibleForm)
            x, y = _center(target) if via_frame else target.center
            send = pixel_tap if via_frame or page.multi_window else native_tap
            return callable(send) and dispatch(page, "tap", dict(x=x, y=y), title, expected, partial(send, x, y),
                                               opening_entry=opening_entry)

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
            page = locate(opening=package == XHS_PACKAGE, entry_point=activation_point)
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
                if package == XHS_PACKAGE and not submit_existing_only:
                    probe = page.entry_candidates if page else None
                    steps.record_geometry(dict(stage="SEARCH_ENTRY_CANDIDATES", source="native_search_entry",
                                               coordinate_space="android_xyxy_exclusive",
                                               **(probe or {"android_candidates": [], "android_selection": "tree_unavailable"})))
                if not (page and page.button and not submit_existing_only):
                    return result("系统控件树未能确认唯一搜索入口，需要从截图定位。")
                if package == XHS_PACKAGE:
                    source, _ = dispatch_xhs_entry(device, chat, steps, context, remaining)
                    if source is None:
                        return result("Android 未能确定唯一搜索入口，需要从截图定位。")
                else:
                    try:
                        if not tap(page, page.button, "打开搜索入口", "出现目标应用的搜索编辑框。", opening_entry=True):
                            return result("搜索入口在点击前已变化。")
                    except SearchEntryConflict as exc:
                        steps.record_geometry(dict(stage="SEARCH_ENTRY", source="native_search_entry", review_outcome="rejected",
                                                   failure_reason=exc.evidence["failure_reason"], window_evidence=exc.evidence))
                        return result(str(exc))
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

        previous = page.native_receiver
        if isinstance(page, VisibleForm):
            expected_field_bounds = page.field
        if page.value != query:
            if not before_input:
                return result("尚未在已聚焦的搜索框确认完整搜索词。")
            if replace_query:
                title, send = "全选并粘贴搜索词", partial(replace_query, query)
            elif page.value != "":
                require(not isinstance(page, VisibleForm), "无法确认搜索框为空或仅显示推荐占位词。")
                return result("需要核对搜索框中的已有内容。", review=True)
            elif chat.text_input or callable(getattr(device, "type_ascii", None)):
                title = "输入搜索词"
                send = partial(apply_move, device, TextInput(action="text", args=TextArgs(text=query)), chat, serial)
            else:
                return result("当前设备缺少文字输入通道。")
            typed = dispatch(page, "text", dict(text=query), title, "在同一搜索框读回完整原词。", send)
            if not typed:
                return result(input_rejection or "输入前搜索框状态已改变。")
        before_input = False
        if typed or isinstance(page, VisibleForm) and page.before_input:
            steps.update("verifying", observation="读取同一搜索框的实际文字。")
            started = monotonic()
            page = reviewed(locate(input_form.native_receiver if typed else previous, value=query, allow_visual=True))
            if isinstance(page, _SearchScreen) and not page.ocr_screen and page.native_matches(query) is True:
                steps.diagnose("已从 Android 搜索框直接读回完整原词。", monotonic() - started)
        if not page:
            return result("尚未在同一搜索框中确认完整搜索词。")
        require(page.value == query, "未在搜索框中读到完整原词，已停止提交。")
        present = True
        context.setdefault("tool_evidence", []).append(dict(number=steps.current["number"], action="text", package=package,
                                                            evidence="已在搜索框中读回完整原词。"))
        expected = "目标应用显示原词的结果列表或明确的空结果页。"
        if isinstance(page, _SearchScreen) and not (page.button and callable(pixel_tap if page.multi_window else native_tap)):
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
            if not guard:
                return result("已确认完整搜索词，当前没有可确定的搜索提交控件。")
            trusted = bool(typed and input_form.native_receiver and not page.needs_review
                           and page.native_matches(query) is True)
            submit_only = trusted or bool(page.ocr_screen)
            page = visual(page.native_receiver, submit_only=submit_only, readback_page=page if submit_only else None)
        require(page.value == query, "未在同一搜索框中读到完整原词，已停止提交。")
        require(page.button, "未能定位可用的搜索提交按钮。")
        if not tap(page, page.button, "点击搜索按钮", expected):
            return result("搜索提交按钮或搜索框在提交前已变化。")
        return result("已提交搜索，等待核验结果页。", submitted=True)
