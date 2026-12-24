"""Bind independent screenshot evidence to an Android search field and its submit control."""
from dataclasses import dataclass, field as dataclass_field, replace
from concurrent.futures import Future, wait
from functools import partial
import re
from threading import Thread
from time import monotonic
from typing import Callable, Literal
from unicodedata import category

from PIL import ImageChops, ImageStat
from pydantic import Field, ValidationError, model_validator

from core.schemas import GuardVerdict, TargetBounds
from mobile.ime import EditorBlock
from mobile.ui_tree import UiNode
from models.base import ModelError, ModelTimeout
from perception.screenshot import Screenshot
from phone_agent.control import ChatHalted
from phone_agent.decisions import PhoneDecision
from phone_agent.search_region import accepts_editor, search_region
from phone_agent.target_identity import compatible_editors
from phone_agent.ui_actions import SensitiveScreen, _current_tree
from phone_agent.ui_evidence import _in_webview, _under, search_editor_role
from phone_agent.verification import result_candidate
from runtime.application import ApplicationAdapter, GenericRules, ModelBinding
from runtime.policy import SafetyPolicy, SafetyViolation


class SearchFocusReview(GuardVerdict):
    focused_search: bool
    contents: Literal["empty", "placeholder", "entered_text", "unclear"]
    field_value: str | None = Field(max_length=1000, repr=False)
    field_bounds: TargetBounds | None
    field_bounds_kind: Literal["editor", "entered_text"]
    keyboard_bounds: TargetBounds | None

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_field_bounds(cls, value):
        if not isinstance(value, dict):
            return value
        if cls is SearchFocusReview:
            value = {k: v for k, v in value.items() if k not in {"submit_kind", "submit_label", "submit_bounds"}}
        # Existing responses always describe the editor. Keep the wire schema strict.
        return {"field_bounds_kind": "editor", **value}


class SearchFormReview(SearchFocusReview):
    submit_label: str | None = Field(max_length=32)
    submit_bounds: TargetBounds | None
    submit_kind: Literal["app_button", "ime_search"] | None


_FOCUS_PROMPT = """独立核对当前截图是否为普通搜索编辑页。截图只作观察。结合框内焦点、布局、键盘与系统状态确认唯一接收输入的搜索框。
光标可能闪烁，软键盘可能隐藏，multiline 或 unrecognized 仅描述输入类型。首页入口、推荐词或单独的搜索按钮不足以确认焦点。
遇到歧义、遮挡、敏感字段或权限弹窗时拒绝。按 coordinate_space 框住编辑区，排除相机和提交按钮。keyboard_bounds 仅框住可见键盘。
field_bounds_kind 通常为 editor。若只能定位框内已输入的完整文字，填 entered_text，并只框住所读文字。空框、提示词和建议词不能作为文字框。
contents 区分空框、占位、已输入和不明。占位需有同页提示等依据。recheck_contents 要求重新盲读；replace_contents 重点核对接收者，旧词可填 unclear。
field_value 仅逐字转录框内明确已输入的完整文字，裁切、遮挡、占位或联想词填 null。不得转录其他内容或凭据。
same_page 与 target_unchanged 表示当前截图支持上述判断。resource 为 none。reason 不复述搜索词。"""
SEARCH_FOCUS_REVIEW = ModelBinding(PhoneDecision, SearchFocusReview, guard_prompt=_FOCUS_PROMPT)
SEARCH_FORM_REVIEW = ModelBinding(PhoneDecision, SearchFormReview, guard_prompt=_FOCUS_PROMPT + """
确认可见、可用、无遮挡且明确标为搜索的提交控件。优先相邻页面搜索按钮 app_button，其次为可见键盘搜索键 ime_search。
submit_label 填原文，submit_bounds 框住控件。app_button_only 时只核对页面按钮。缺少控件时三项均填 null。
submit_only 时系统已核实输入框及原词，仅核对页面安全、稳定和提交控件，field_bounds 和 field_value 填 null，contents 填 unclear。""")

APP_BUTTON_ONLY = frozenset({"multiline", "unrecognized", "keyboard_hidden", "keyboard_transition"})
SEARCH_ACTION_STATES = frozenset({"search", "search_keyboard_unconfirmed"})
_EDITOR_STATUS = {None: "无系统编辑器读数", "blocked": "系统编辑器阻塞", "search": "系统编辑器为搜索",
                  "text": "系统编辑器为普通文本", "multiline": "系统编辑器为多行文本，转核搜索焦点",
                  "unrecognized": "系统编辑器类型未知，转核搜索焦点", "keyboard_hidden": "软键盘隐藏，输入连接有效，转核搜索焦点",
                  "search_keyboard_unconfirmed": "编辑器声明搜索动作，键盘可见性需从页面核实"}
_SEARCH_LABELS = {"搜索", "搜尋", "search"}
SEARCH_BUTTON_LABELS = _SEARCH_LABELS | {"搜索按钮", "搜尋按鈕", "search button", "提交查询", "提交搜索", "执行搜索", "submit query"}
_OTHER_CONTROLS = {"android.widget.Button", "android.widget.ImageButton", "android.widget.CheckBox",
                   "android.widget.Switch", "android.widget.Spinner"}


class SearchConflict(ChatHalted):
    """A host observation safe to include in the run log."""


class GeometryConflict(SearchConflict):
    def __init__(self, geometry):
        reason = ("搜索框定位与 Android 报告的应用内容区或系统栏位置冲突。"
                  if geometry.get("failure_reason") == "editor_outside_app_content"
                  else "原生输入焦点与视觉搜索框位置不符，未能确认同一搜索框。")
        super().__init__(reason)
        self.geometry = geometry


class FocusReviewTimeout(SearchConflict):
    """The current form review budget is spent. No further input is authorized by this reply."""


class FocusReviewBudget:
    def __init__(self, limits):
        self.seconds_left = limits.search_focus_review_seconds
        self.attempts_left = limits.search_focus_review_attempts

    def allowance(self, remaining):
        seconds = min(remaining(), self.seconds_left)
        if seconds <= 0 or self.attempts_left <= 0:
            raise FocusReviewTimeout("搜索框视觉核验已达到时间或次数上限。")
        return seconds

    def review(self, guard, screen, candidate, request, seconds, remaining):
        # Only the read-only model request runs off-thread. Late replies own no input lease.
        result = Future()
        started = monotonic()
        self.attempts_left -= 1

        def request_verdict():
            try:
                result.set_result(guard.review(screen, candidate, request, seconds))
            except BaseException as exc:
                result.set_exception(exc)

        Thread(target=request_verdict, name="phone-search-focus-review", daemon=True).start()
        try:
            while True:
                left = min(remaining(), started + seconds - monotonic())
                if left <= 0:
                    raise FocusReviewTimeout("搜索框视觉核验超时。")
                if not wait((result,), timeout=min(.1, left)).done:
                    continue
                reply = result.result()
                if monotonic() - started >= seconds:
                    raise FocusReviewTimeout("搜索框视觉核验超时。")
                return reply
        except (TimeoutError, ModelTimeout) as exc:
            raise FocusReviewTimeout("搜索框视觉核验超时。") from exc
        finally:
            self.seconds_left -= monotonic() - started


class EditorConflict(SearchConflict):
    def __init__(self, detail):
        super().__init__("系统编辑器阻塞 · " + detail.value + "。")
        self.detail = detail


class ReadbackConflict(SearchConflict):
    """A post-input mismatch that can be recorded without the text."""


class ContentRecheck(SearchConflict):
    def __init__(self, reason, receiver):
        super().__init__(reason)
        self.receiver = receiver


def require(condition, reason):
    if not condition:
        raise SearchConflict(reason)


def editor_status(state):
    if state == "keyboard_transition":
        return "原生搜索焦点及输入连接已确认，软键盘的可见状态尚未稳定"
    return _EDITOR_STATUS[state]


def editor_snapshot(device, package, *, locating_entry=False, named_focus=False):
    snapshot = getattr(device, "search_receiver_snapshot", None) or getattr(device, "search_editor_snapshot", None)
    observe = getattr(device, "search_editor_observation", None)
    detail = connection = None
    if callable(snapshot):
        state, detail, connection = snapshot(package)
    elif callable(observe):
        state, detail = observe(package)
    else:
        read = getattr(device, "search_editor_state", None)
        state = read(package) if callable(read) else None
    if state not in _EDITOR_STATUS or (state in {"keyboard_hidden", "search_keyboard_unconfirmed"} and not connection):
        return "blocked", None, None
    if state != "blocked" or not isinstance(detail, EditorBlock):
        return state, None, connection
    if named_focus and connection and detail is EditorBlock.KEYBOARD_TRANSITION:
        return "keyboard_transition", None, connection
    if not detail.waitable and not (locating_entry and detail in {EditorBlock.FIELD, EditorBlock.NULL_FIELD}):
        raise EditorConflict(detail)
    return state, detail, connection


def _window(device, package):
    read = getattr(device, "foreground_window", None)
    window = read(package) if callable(read) else None
    require(window != b"", "无法确认当前搜索窗口。")
    return window


def check_recipient(window, connection, current_window, current_connection):
    require(window is None or window == current_window, "搜索窗口已改变。")
    require(connection is None or connection == current_connection, "系统输入接收框在复核时发生改变。")


def search_tree(device, package, remaining, *, fallback=None, keep_mixed=False):
    """Return the tree and whether the app was located via the multi-window reader."""
    read = partial(_current_tree, device, remaining, expected_package=package)
    tree, _ = read()
    if keep_mixed and tree and any(node.package == package for node in tree.nodes):
        return tree, False
    if fallback and (not tree or tree.sole_package != package):
        other, _ = read(read=fallback)
        if other:
            return other, True
    return tree, False


def searched_field_role(tree, node):
    role = search_editor_role(node)
    if not role and any(n.package == node.package and n.class_name == "android.widget.SearchView"
                        and n.enabled and _under(node, n) for n in tree.nodes):
        return "search"
    return role


def focused_editor(tree, package):
    focused = [n for n in tree.nodes if n.focused] if tree else []
    if not focused:
        return None
    node = max(focused, key=lambda n: len(n.path))
    require(all(n.package == package for n in focused), "原生控件树的焦点属于其他窗口。")
    require(all(_under(node, n) and (n == node or n.class_name != "android.widget.EditText") for n in focused),
            "原生控件树报告多个不同的焦点。")
    if node.class_name == "android.widget.EditText":
        require(node.enabled and node.editable is not False and node.password is False and search_editor_role(node) != "conversation",
                "原生焦点指向受限或非搜索输入框。")
        return node
    require(node.class_name not in _OTHER_CONTROLS, "原生焦点在其他操作控件上。")
    return None


def _focus_evidence(device, package, remaining, app_button=None):
    point = _center(app_button) if app_button else None
    read = getattr(device, "read_focused_app_editor", None)
    fallback = partial(read, package, point) if callable(read) else None
    tree, _ = search_tree(device, package, remaining, fallback=fallback, keep_mixed=True)
    if app_button and tree:
        for n in tree.nodes:
            if n.contains(*point) and (n.class_name in {"android.widget.Button", "android.widget.ImageButton"}
                                       or same_control(native_bounds(n), app_button)):
                labels = {s.strip().casefold() for s in (n.text, n.description) if s.strip()}
                require(n.enabled and n.package == package and labels <= SEARCH_BUTTON_LABELS, "原生控件与视觉审查的页面搜索按钮冲突。")
    node = focused_editor(tree, package)
    named = node and tree.sole_package == package and searched_field_role(tree, node) == "search" and not _in_webview(tree, node)
    return node, bool(named), tree


def _native_focus(device, package, remaining, *, app_button=None):
    return _focus_evidence(device, package, remaining, app_button)[0]


def same_editor(old, current):
    return old is not None and current is not None and old.identity == current.identity


def native_bounds(node):
    left, top, right, bottom = node.bounds
    return TargetBounds(left=left, top=top, right=right - 1, bottom=bottom - 1)


def native_editor_value(node):
    if node.showing_hint is True:
        return ""
    return None if node.showing_hint is None and node.hint and node.text == node.hint else node.text


def labelled_editor_text(node):
    text = native_editor_value(node) if node else None
    match = re.fullmatch(r"(?:搜索|搜尋|search)(?:, |，|: |：)(.*)", text or "", re.I | re.S)
    return match[1] if match else None


def can_ocr_search_text(node, query):
    """OCR may fill a missing value or clarify an Android search label, never an explicit mismatch."""
    if not node or node.showing_hint is True:
        return False
    if node.showing_hint is None and node.hint == query:
        return False
    return native_editor_value(node) is None or not node.text or labelled_editor_text(node) == query


def _needs_ocr(node, query, verify_readback):
    if native_editor_value(node) == query and labelled_editor_text(node) is None:
        return False
    if verify_readback and can_ocr_search_text(node, query):
        return True
    raise ReadbackConflict("提交前未在已确认的原生搜索框读到完整原词。")


def _verify_ocr(verify_readback, screen, node):
    if not verify_readback(screen, node):
        raise ReadbackConflict("本地 OCR 未在已确认的原生搜索框读到完整原词。")


def _center(box):
    return (box.left + box.right) // 2, (box.top + box.bottom) // 2


def _contains(box, point):
    return box.left <= point[0] <= box.right and box.top <= point[1] <= box.bottom


def _overlaps(first, last):
    return first.left <= last.right and last.left <= first.right and first.top <= last.bottom and last.top <= first.bottom


def same_control(first, last):
    if not first or not last:
        return False
    width = min(first.right, last.right) - max(first.left, last.left)
    height = min(first.bottom, last.bottom) - max(first.top, last.top)
    return (2 * width >= max(first.right - first.left, last.right - last.left)
            and 2 * height >= max(first.bottom - first.top, last.bottom - last.top))


def inspect_editor_geometry(android_field: TargetBounds, observed: TargetBounds, *,
                            kind: Literal["editor", "text"], before_input: bool) -> dict:
    """Compare original-image, inclusive pixel bounds without recording field contents."""
    if kind not in {"editor", "text"}:
        raise ValueError("Unknown search bounds kind")
    width = max(0, min(android_field.right, observed.right) - max(android_field.left, observed.left) + 1)
    height = max(0, min(android_field.bottom, observed.bottom) - max(android_field.top, observed.top) + 1)
    field_size = [android_field.right - android_field.left + 1, android_field.bottom - android_field.top + 1]
    observed_size = [observed.right - observed.left + 1, observed.bottom - observed.top + 1]
    valid = min(field_size + observed_size) > 0
    coverage = width * height / (observed_size[0] * observed_size[1]) if valid else 0.0
    center_inside = valid and (2 * android_field.left <= observed.left + observed.right <= 2 * android_field.right
                               and 2 * android_field.top <= observed.top + observed.bottom <= 2 * android_field.bottom)
    old = valid and same_control(android_field, observed)
    failure = None
    if not valid:
        failure = "invalid_dimensions"
    elif kind == "editor" and not old:
        failure = "editor_overlap_below_half"
    elif kind == "text" and not center_inside:
        failure = "text_center_outside_editor"
    elif kind == "text" and coverage < 0.8:
        failure = "text_coverage_below_80_percent"
    return dict(stage="PRE_PASTE_VERIFICATION" if before_input else "POST_PASTE_VERIFICATION",
                coordinate_space="original_pixel_xyxy_inclusive",
                android_input_rect=[android_field.left, android_field.top, android_field.right, android_field.bottom],
                android_input_size=field_size, vision_rect_kind=kind,
                **{f"vision_{kind}_rect": [observed.left, observed.top, observed.right, observed.bottom]},
                vision_size=observed_size, overlap_width=width, overlap_height=height,
                coverage=coverage, center_inside=center_inside, failure_reason=failure,
                old_verification="PASSED" if old else "FAILED",
                new_verification="FAILED" if failure else "PASSED")


def _check_editor_geometry(field, observed, kind, before_input, record_geometry, *, source=None, region=None):
    geometry = inspect_editor_geometry(field, observed, kind=kind, before_input=before_input)
    if source:
        geometry.update(source)
    if region:
        geometry["native_outside_candidate_region"] = not accepts_editor(region, field)
        if geometry["native_outside_candidate_region"] or not accepts_editor(region, observed):
            geometry.update(failure_reason="editor_outside_app_content", new_verification="FAILED")
    if record_geometry:
        record_geometry(geometry)
    if geometry["failure_reason"]:
        raise GeometryConflict(geometry)


def adjacent_button(field, button):
    gap = max(field.left - button.right, button.left - field.right)
    height = max(field.bottom - field.top, button.bottom - button.top)
    return (0 <= gap <= 2 * height and field.top <= _center(button)[1] <= field.bottom
            and button.top <= _center(field)[1] <= button.bottom)


def has_query_completion(tree, editor, query):
    return any(node.package == editor.package and node.enabled and node.bounds[1] >= editor.bounds[3]
               and not _under(node, editor)
               and any(label.startswith(query) and label != query for label in (node.text, node.description))
               and not _in_webview(tree, node) for node in tree.nodes)


def _pixels(bounds, space, screen, *, minimum_size=9):
    if not bounds:
        return None
    if space == "normalized_1000":
        if max(bounds.model_dump().values()) > 1000:
            return None
        extents = dict(left=screen.width, right=screen.width, top=screen.height, bottom=screen.height)
        bounds = TargetBounds(**{k: round(v * (extents[k] - 1) / 1000) for k, v in bounds})
    elif space != "original_pixel":
        return None
    if (bounds.left + minimum_size - 1 <= bounds.right < screen.width
            and bounds.top + minimum_size - 1 <= bounds.bottom < screen.height):
        return bounds


def _reviewed_controls(review, space, screen, state, app_only, *, node, before_input, submit_only, record_geometry,
                       region=None):
    require(review.same_page and review.target_unchanged, "独立审查未确认页面或目标稳定。")
    pixels = partial(_pixels, space=space, screen=screen)
    keyboard = pixels(review.keyboard_bounds)
    native = native_bounds(node) if node else None
    text_box = review.field_bounds_kind == "entered_text"
    field = native if submit_only else pixels(review.field_bounds, minimum_size=1 if text_box else 9)
    require(field, "独立审查未给出有效编辑区坐标。")
    if not submit_only:
        if text_box:
            require(native and review.contents == "entered_text" and review.field_value,
                    "缺少可绑定已输入文字区域的原生编辑框或完整读数。")
        if native:
            raw = review.field_bounds
            source = dict(source="visual_review", reported_space=space, screen_size=[screen.width, screen.height],
                          reported_rect=[raw.left, raw.top, raw.right, raw.bottom])
            _check_editor_geometry(native, field, "text" if text_box else "editor", before_input, record_geometry,
                                   source=source, region=region)
            if text_box:
                field = native
        elif not accepts_editor(region, field):
            raise GeometryConflict({"stage": "PRE_PASTE_VERIFICATION" if before_input else "POST_PASTE_VERIFICATION",
                                    "source": "visual_review", "vision_rect_kind": "editor",
                                    "reported_space": space, "reported_rect": list(review.field_bounds.model_dump().values()),
                                    "vision_editor_rect": list(field.model_dump().values()),
                                    "failure_reason": "editor_outside_app_content", "new_verification": "FAILED"})
    require(0 <= field.left <= field.right < screen.width and 0 <= field.top <= field.bottom < screen.height,
            "输入框位置超出当前截图。")
    if keyboard and (app_only or state == "search_keyboard_unconfirmed"):
        require(not _overlaps(field, keyboard), "视觉搜索框与键盘区域重叠，未能绑定应用输入焦点。")
    if not isinstance(review, SearchFormReview):
        return field, None, None
    button = pixels(review.submit_bounds)
    label = (review.submit_label or "").strip().casefold()
    if not button:
        issue = "无有效提交控件坐标"
    elif label not in _SEARCH_LABELS | {"搜索键", "搜尋鍵", "search key"}:
        issue = "提交控件未标明搜索"
    elif app_only and (label not in _SEARCH_LABELS or review.submit_kind != "app_button" or (keyboard and _overlaps(button, keyboard))):
        issue = "仅可使用明确的页面搜索按钮"
    elif review.submit_kind == "app_button" and adjacent_button(field, button):
        return field, button, None
    elif review.submit_kind == "ime_search" and state == "text":
        issue = "键盘动作与系统编辑器冲突"
    elif (review.submit_kind == "ime_search" and keyboard and field.bottom < keyboard.top
          and _center(button)[1] > _center(keyboard)[1] and _contains(keyboard, (button.left, button.top))
          and _contains(keyboard, (button.right, button.bottom))):
        return field, button, None
    else:
        issue = "提交控件位置与类型不符"
    return field, None, issue


def _describe_readback(source, observed, query):
    if observed is None:
        return f"{source}未读到已输入的文字"
    if observed == query:
        return f"{source}与原词一致"
    index = next((i for i, (a, b) in enumerate(zip(observed, query)) if a != b), min(len(observed), len(query)))
    detail = f"{source} {len(observed)} 个字符，原词 {len(query)} 个字符，首处差异在第 {index + 1} 位"
    if observed.strip() == query.strip():
        detail += "，仅首尾空白不同"
    char = observed[index:index + 1]
    if char and (char.isspace() or category(char) == "Cf"):
        detail += f"（该位为空白或格式字符 U+{ord(char):04X}）"
    return detail


@dataclass(frozen=True)
class VisibleForm:
    review: SearchFocusReview
    field: TargetBounds
    button: TargetBounds | None
    screen: Screenshot
    system_editor: str | None
    app_button_only: bool = False
    native_receiver: UiNode | None = None
    query: str | None = dataclass_field(default=None, repr=False)
    before_input: bool = True
    rechecked: bool = False
    replace_contents: bool = False
    window: bytes | None = dataclass_field(default=None, repr=False)
    connection: bytes | None = dataclass_field(default=None, repr=False)
    before_paste_text: str | None = dataclass_field(default=None, repr=False, compare=False)
    bound_readback: bool = False
    verify_readback: Callable[[Screenshot, UiNode], bool] | None = dataclass_field(default=None, repr=False, compare=False)
    display_rotation: int | None = None
    review_frame: "_ReviewFrame | None" = dataclass_field(default=None, repr=False, compare=False)
    geometry_recorder: Callable | None = dataclass_field(default=None, repr=False, compare=False)

    editor_count: int | None = dataclass_field(default=None, compare=False)

    @property
    def no_submit_control(self) -> bool:
        return (
            isinstance(self.review, SearchFormReview)
            and self.button is None
            and self.review.submit_label is None
            and self.review.submit_bounds is None
            and self.review.submit_kind is None
        )

    def bind_editor(self, node, bounds=None, *, require_current=False, record_geometry=None):
        if self.native_receiver and (node or require_current):
            same = (compatible_editors(self.native_receiver, node) if self.bound_readback and self.editor_count == 1
                    else same_editor(self.native_receiver, node))
            require(same, "原生输入接收框在复核时发生改变。")
        elif node:
            # A caller can supply an earlier or later UI-tree sample. Pair it with the actual review frame.
            frame = self.review_frame
            recorder = record_geometry or self.geometry_recorder
            source = None
            if frame:
                initial = frame.geometry or {}
                source = dict(source="independent_native_binding", source_review_frame_id=initial.get("frame_id"),
                              review_outcome=frame.outcome, reported_space=frame.space,
                              reported_rect=list(self.review.field_bounds.model_dump().values()),
                              editor_candidate_region=frame.region,
                              screenshot_to_binding_ms=round(1000 * (monotonic() - frame.screen.captured_at)))

            def record_pair(geometry):
                if frame and geometry["failure_reason"]:
                    recorder(geometry, screen=frame.screen, model_input=frame.screen, display_rotation=frame.rotation)
                else:
                    recorder(geometry)

            _check_editor_geometry(native_bounds(node), self.field, "editor", self.before_input,
                                   record_pair if recorder else None, source=source)
        require(not bounds or same_control(bounds, self.field), "未能在同一搜索框中确认输入与提交控件。")
        return self

    def check_binding(self, current):
        check_recipient(self.window, self.connection, current.window, current.connection)
        self.bind_editor(current.native_receiver, current.field, require_current=True)

    def matches_displayed_hint(self, node):
        value = self.review.field_value
        return (self.before_input and self.query is not None and node is not None and node.showing_hint is True
                and self.review.contents == "entered_text" and bool(value) and value != self.query and value == (node.text or node.hint))

    @property
    def value(self):
        review, node = self.review, self.native_receiver
        if self.bound_readback:
            # Captured only after the native value or the bound OCR read has passed.
            return self.query
        if self.replace_contents:
            native_agrees = not node or (not node.showing_hint and (not node.text or native_editor_value(node) == self.query))
            if native_agrees and review.contents == "entered_text" and review.field_value == self.query:
                return self.query
            return None
        if review.contents == "entered_text":
            return "" if self.matches_displayed_hint(node) else review.field_value or None
        if review.contents in {"empty", "placeholder"} and review.field_value is None:
            return ""
        return None

    def content_evidence(self, node):
        hints = {None: "原生有文字、占位标记缺失", True: "原生明确占位", False: "原生明确非占位"}
        native = hints[node.showing_hint] if node and (node.text or node.showing_hint) else "原生未暴露文字"
        if node and not node.showing_hint and self.query:
            if node.text == self.query:
                native = "原生文字与原词相同"
            elif labelled_editor_text(node) == self.query:
                native = "原生文字为搜索标签及完整原词"
        visual = {"empty": "空框", "placeholder": "占位词", "entered_text": "已输入文字", "unclear": "内容待确认"}
        return " · ".join(("粘贴前" if self.before_input else "读回/提交前", native, "视觉" + visual[self.review.contents]))

    def conflict_reason(self, node):
        reason = "同一搜索框的原生内容与视觉读回冲突。" + self.content_evidence(node)
        if self.before_input or self.query is None:
            return reason
        fields = [reason, _describe_readback("安卓读数", node.text, self.query)]
        if self.before_paste_text is not None:
            fields.append("安卓读数与粘贴前" + ("相同" if node.text == self.before_paste_text else "不同"))
        if node.hint and node.text == node.hint:
            fields.append("安卓读数与控件的提示词相同")
        visual = self.review.field_value if self.review.contents == "entered_text" else None
        return " · ".join([*fields, _describe_readback("视觉读数", visual, self.query)])

    def check_contents(self, node):
        visual, native = self.value, native_editor_value(node)
        if visual is None:
            return  # The caller can re-read this receiver, but cannot submit an unknown value.
        if not self.before_input and self.query and labelled_editor_text(self.native_receiver) == self.query:
            if visual != self.query or node.text != self.native_receiver.text or labelled_editor_text(node) != self.query:
                raise ReadbackConflict(self.conflict_reason(node))
            require(self.button and (self.review.submit_kind != "ime_search" or self.system_editor in SEARCH_ACTION_STATES),
                    "已核对带标签的搜索词，未能确认页面搜索按钮或键盘搜索键。")
        elif self.matches_displayed_hint(self.native_receiver) and not self.matches_displayed_hint(node):
            raise SearchConflict(self.conflict_reason(node))
        elif visual == native or (not node.showing_hint and (not node.text or visual == node.text)):
            return
        elif visual == "" and node.showing_hint is None and self.query is not None and node.text != self.query:
            if self.review.contents != "placeholder" or (native is not None and (self.rechecked or node.hint)):
                raise ContentRecheck(self.conflict_reason(node), node)
        elif self.before_input or self.query is None:
            raise SearchConflict(self.conflict_reason(node))
        else:
            raise ReadbackConflict(self.conflict_reason(node))

    def check_field(self, node, *, record_geometry=None):
        self.bind_editor(node, require_current=True, record_geometry=record_geometry)
        if self.bound_readback:
            _needs_ocr(node, self.query, self.verify_readback)
        elif node and not self.replace_contents:
            self.check_contents(node)

    def check_layout(self, tree, package):
        if self.display_rotation is not None:
            require(tree and tree.display_rotation == self.display_rotation, "屏幕旋转信息已改变，无法沿用此前的坐标。")
        require(accepts_editor(search_region(tree, package), self.field), "编辑区已移出当前应用内容范围。")


def _check_pixels(device, form, limits, node):
    """Check the button and any required readback on one frame. Return whether OCR ran."""
    needs_ocr = form.bound_readback and _needs_ocr(node, form.query, form.verify_readback)
    check_field = node is None and form.connection is None
    if form.bound_readback:
        check_field = False
    elif not form.before_input:
        check_field = node is None or native_editor_value(node) != form.value or labelled_editor_text(node) is not None
    if not (check_field or form.button or needs_ocr):
        return False
    old, new = form.screen, device.screenshot()
    require((old.width, old.height) == (new.width, new.height), "搜索窗口尺寸已改变。")
    if needs_ocr:
        _verify_ocr(form.verify_readback, new, node)
    if old.fingerprint == new.fingerprint:
        return needs_ocr
    threshold = limits.pre_action_change_threshold
    if form.button:
        require(old.target_difference(new, form.button, include_context=False) <= threshold, "点击前搜索提交控件已改变。")
    if check_field:
        f = form.field
        crop = (f.left, f.top, f.right + 1, f.bottom + 1)
        delta = ImageChops.difference(old.image().crop(crop), new.image().crop(crop))
        changed = delta.getbbox()
        if changed and not form.before_input and labelled_editor_text(form.native_receiver) is not None:
            width, height = changed[2] - changed[0], changed[3] - changed[1]
            require(width <= max(3, delta.height // 12) and height >= 3 * width, "提交前搜索框的文字外观已改变，无法确认完整原词。")
        require(sum(ImageStat.Stat(delta).mean) / (3 * 255) <= threshold, "输入接收框的外观已明显改变，无法确认仍是同一搜索框。")
    return needs_ocr


def _check_app(device, package, remaining):
    remaining()
    require(getattr(device, "foreground_package", lambda: None)() == package, "无法确认搜索应用仍在前台。")


def _fresh(screen, limits):
    require(monotonic() - screen.captured_at <= limits.max_observation_age_seconds, "表单审查截图已过期。")


def checked_form(device, package, form, limits, remaining, steps=None, *, refresh=None):
    """Return the exact form and editor that passed the final dispatch check."""
    start = monotonic()
    node = tree = None
    try:
        if not form.before_input and form.query is not None:
            require(form.value == form.query, "未在同一搜索框中读到完整原词，已停止提交。")
        app_button = form.button if getattr(form.review, "submit_kind", None) == "app_button" else None
        node, named_focus, tree = _focus_evidence(device, package, remaining, app_button)
        form.check_layout(tree, package)
        form.check_field(node, record_geometry=steps.record_geometry if steps else None)
        if _check_pixels(device, form, limits, node):
            # OCR can take long enough for focus or the button under the tap to change.
            node, named_focus, tree = _focus_evidence(device, package, remaining, app_button)
            form.check_layout(tree, package)
            form.check_field(node)
        window = _window(device, package) if form.window is not None else None
        state, detail, connection = editor_snapshot(device, package, named_focus=named_focus)
        check_recipient(form.window, form.connection, window, connection)
        require(state != "blocked", "系统编辑器阻塞" + (" · " + detail.value if detail else "") + "。")
        visibility_change = (named_focus and form.native_receiver and form.connection and (form.before_input or app_button)
                             and "keyboard_transition" in (form.system_editor, state))
        require(visibility_change or state == form.system_editor or (not form.system_editor and state not in APP_BUTTON_ONLY),
                "系统编辑器状态与当前搜索框不符。" + editor_status(state))
        require(not (form.button and form.review.submit_kind == "ime_search" and state == "text"), "当前键盘操作不支持搜索。")
        _check_app(device, package, remaining)
        _fresh(form.screen, limits)
    except (SearchConflict, SensitiveScreen) as exc:
        if isinstance(exc, GeometryConflict) and not hasattr(exc, "receiver"):
            exc.receiver = node
            exc.window, exc.connection = form.window, form.connection
            exc.display_rotation = form.display_rotation if form.display_rotation is not None else getattr(tree, "display_rotation", None)
        retry = isinstance(exc, ContentRecheck) and refresh and not form.rechecked
        if steps:
            steps.diagnose(str(exc) + (" · 将只读复核一次" if retry else ""), monotonic() - start)
        if not retry:
            raise
        current = refresh(exc.receiver)
        form.check_binding(current)
        if (not current.rechecked or not same_editor(exc.receiver, current.native_receiver) or current.value != form.value
                or current.before_input != form.before_input or (form.app_button_only and not current.app_button_only)):
            return None
        if form.button and (current.review.submit_kind != form.review.submit_kind or not same_control(form.button, current.button)):
            return None
        return checked_form(device, package, current, limits, remaining, steps)
    return replace(form, native_receiver=node)


def form_current(device, package, form, limits, remaining, steps=None, *, refresh=None, on_current_field=None):
    current = checked_form(device, package, form, limits, remaining, steps, refresh=refresh)
    if current and on_current_field:
        on_current_field(current.native_receiver)
    return current is not None


@dataclass
class _ReviewFrame:
    screen: Screenshot
    node: UiNode | None
    rotation: int | None
    region: dict | None
    tree_read_at: float
    native_focus_evidence: dict
    geometry: dict | None = None
    space: str | None = None
    review: SearchFocusReview | None = None
    outcome: str = "inconclusive"

    def measure(self, geometry):
        self.geometry = geometry

    def save(self, steps, before_input):
        if self.geometry is None:
            if not before_input:
                return
            # A timeout has a known request frame. Only record a box if it was observed.
            review = self.review
            raw = review.field_bounds if review else None
            mapped = _pixels(raw, self.space, self.screen, minimum_size=1)
            kind = "text" if review and review.field_bounds_kind == "entered_text" else "editor"
            self.geometry = dict(stage="PRE_PASTE_VERIFICATION", source="visual_review",
                                 coordinate_space="original_pixel_xyxy_inclusive", reported_space=self.space,
                                 reported_rect=list(raw.model_dump().values()) if raw else None,
                                 android_input_rect=list(native_bounds(self.node).model_dump().values()) if self.node else None,
                                 vision_rect_kind=kind, failure_reason=None if self.outcome == "accepted" else self.outcome,
                                 **{f"vision_{kind}_rect": list(mapped.model_dump().values()) if mapped else None})
        self.geometry.update(review_outcome=self.outcome, editor_candidate_region=self.region, native_focus_evidence=self.native_focus_evidence,
                             ui_tree_to_screenshot_ms=round(1000 * (self.screen.captured_at - self.tree_read_at)))
        steps.record_geometry(self.geometry, screen=self.screen, model_input=self.screen, display_rotation=self.rotation)


def _focus_facts(node, tree, package, query, state, window, connection):
    relation = "unavailable"
    if node:
        if node.showing_hint is True or (node.showing_hint is None and node.hint and node.hint == node.text):
            relation = "hint" if node.showing_hint else "ambiguous_hint"
        elif not node.text:
            relation = "empty_reading"
        elif query is not None:
            if node.text == query:
                relation = "exact"
            elif labelled_editor_text(node) == query:
                relation = "labelled_exact"
            else:
                relation = "different"
    row_label = completion = None
    if tree and node:
        field = native_bounds(node)
        row_label = any(n.package == package and n.enabled and
                        any(label.strip().casefold() in SEARCH_BUTTON_LABELS for label in (n.text, n.description)) and
                        adjacent_button(field, native_bounds(n)) for n in tree.nodes)
        if query:
            completion = has_query_completion(tree, node, query)
    return dict(text_relation=relation, showing_hint=node.showing_hint if node else None,
                focused=node.focused if node else None, system_editor=state,
                window_known=window is not None, connection_known=connection is not None,
                same_row_submit_label_visible=row_label, query_completion_label_visible=completion,
                app_editor_count=sum(n.package == package and n.class_name == "android.widget.EditText" for n in tree.nodes) if tree else None)


def inspect_form(device, guard, package, context, steps, limits, remaining, changes, *, app_button_only=False, query=None,
                 before_input=True, after_entry=False, recheck_receiver=None, replace_contents=False, before_paste_text=None,
                 verified_editor=None, verify_readback=None, focus_budget=None):
    binding = SEARCH_FOCUS_REVIEW if before_input else SEARCH_FORM_REVIEW
    policy = SafetyPolicy(adapter=ApplicationAdapter(GenericRules(), binding))
    if not before_input or focus_budget is None:
        focus_budget = FocusReviewBudget(limits)
    submit_only = verified_editor is not None
    if submit_only:
        require(not before_input and query, "提交控件需要先绑定已确认的搜索词。")
        _needs_ocr(verified_editor, query, verify_readback)
    observation = "核对搜索框焦点和内容。" if before_input else "读回搜索词并定位提交控件。"
    if submit_only:
        observation = "定位搜索提交控件。"
    candidate = result_candidate("当前应用的搜索表单", observation)
    bound, previous_form = verified_editor if submit_only else recheck_receiver, None
    reason = ""

    def probe(retrying):
        nonlocal bound, previous_form, reason, recheck_receiver, app_button_only
        steps.update("verifying", observation=observation)
        start, status, reason = monotonic(), "", "设备读取或任务中断"
        frame = node = window = connection = rotation = None
        try:
            _check_app(device, package, remaining)
            node, named_focus, tree = _focus_evidence(device, package, remaining)
            tree_read_at = monotonic()
            rotation = tree.display_rotation if tree else None
            if bound and not same_editor(bound, node):
                require(submit_only and compatible_editors(bound, node)
                        and sum(n.class_name == "android.widget.EditText" for n in tree.nodes) == 1,
                        "内容复核时未能绑定原来的原生输入接收框。")
            bound = node
            needs_ocr = submit_only and _needs_ocr(node, query, verify_readback)
            if recheck_receiver:
                require(node.text or node.showing_hint is True, "内容复核时原生文字读数消失。")
                phase = "粘贴前" if before_input else "读回/提交前"
                require(node.showing_hint is not False or node.text == query, f"同一搜索框的原生内容与视觉读回冲突。{phase} · 原生明确非占位")
            state, detail, connection = editor_snapshot(device, package, named_focus=named_focus)
            status = editor_status(state)
            app_button_only |= state in APP_BUTTON_ONLY
            if state == "blocked":
                reason = detail.value if detail else "未能确认当前输入接收者"
                if detail and detail.waitable and before_input and not recheck_receiver:
                    return None
                raise SearchConflict("系统编辑器阻塞 · " + reason)
            need_window = replace_contents or not (node and connection and before_input) or state in APP_BUTTON_ONLY | {"search_keyboard_unconfirmed"}
            window = _window(device, package) if need_window else None
            if previous_form:
                check_recipient(previous_form.window, previous_form.connection, window, connection)
            screen = device.screenshot()
            if needs_ocr:
                _verify_ocr(verify_readback, screen, node)
                remaining()
            rechecking = recheck_receiver is not None or previous_form is not None
            request = dict(expected_package=package, system_search_editor=state, app_button_only=app_button_only,
                           before_input=before_input, recheck_contents=rechecking, replace_contents=replace_contents,
                           extra_forbidden=context.get("extra_forbidden", []), _model_binding=binding)
            if submit_only:
                request["submit_only"] = True
            region = search_region(tree, package, screen)
            if region and not submit_only:
                # Native bounds refer to the original screen even when the wire image is smaller.
                request["editor_candidate_region"] = dict(region, original_size=[screen.width, screen.height])
            try:
                seconds = focus_budget.allowance(remaining)
                frame = _ReviewFrame(screen, node, rotation, region, tree_read_at,
                                     _focus_facts(node, tree, package, query, state, window, connection))
                reply = focus_budget.review(guard, screen, candidate, request, seconds, remaining)
            except FocusReviewTimeout as exc:
                if before_input:
                    raise
                raise FocusReviewTimeout("搜索提交控件核验超时，未发送搜索。") from exc
            remaining()
            frame.space = reply.coordinate_space
            review = binding.guard_schema.model_validate_json(reply.raw)
            frame.review = review
            policy.validate_guard(review)
            if review.resource != "none":
                raise SafetyViolation("Search form review must be read-only")
            _fresh(screen, limits)
            if not submit_only and not review.focused_search:
                frame.outcome = "focus_unconfirmed"
                reason = "独立审查未确认唯一搜索焦点"
                if before_input and not recheck_receiver:
                    return None
                raise SearchConflict(reason)
            field, button, issue = _reviewed_controls(review, reply.coordinate_space, screen, state, app_button_only,
                                                      node=node, before_input=before_input, submit_only=submit_only,
                                                      record_geometry=frame.measure, region=region)
            if recheck_receiver:
                current = _native_focus(device, package, remaining)
                require(current == node or (current and node.showing_hint is None and replace(current, showing_hint=None) == node),
                        "原生输入接收框在复核时发生改变。")
                node = current
            form = VisibleForm(review, field, button, screen, state, app_button_only=app_button_only, native_receiver=node,
                               query=query, before_input=before_input, rechecked=rechecking, replace_contents=replace_contents,
                               editor_count=frame.native_focus_evidence["app_editor_count"],
                               window=window, connection=connection, before_paste_text=before_paste_text,
                               bound_readback=submit_only, verify_readback=verify_readback, display_rotation=rotation,
                               review_frame=frame if node is None else None,
                               geometry_recorder=steps.record_geometry if node is None else None)
            if previous_form:
                previous_form.check_binding(form)
            form.check_field(node)
            if submit_only:
                frame.outcome = "accepted"
                reason = ("本地 OCR 与原词相同" if needs_ocr else "原生文字与原词相同") + " · " + (issue or "提交控件已确认")
                return form
            evidence = form.content_evidence(node)
            require(not rechecking or form.value is not None, "内容复核仍不明确，无法确认完整原词。" + evidence)
            reason = "焦点和编辑区已确认 · " + evidence
            if not before_input:
                if form.value is None and not retrying:
                    previous_form = form
                    reason += " · 将只读复核一次"
                    return None
                reason += " · " + (issue or "提交控件已确认")
            if not replace_contents and form.matches_displayed_hint(node):
                reason += " · 按同一输入框的明确占位处理"
            frame.outcome = "accepted"
            return form
        except (SearchConflict, SensitiveScreen) as exc:
            reason = str(exc)
            if isinstance(exc, (GeometryConflict, FocusReviewTimeout)):
                exc.receiver, exc.window, exc.connection, exc.display_rotation = node, window, connection, rotation
                if frame and isinstance(exc, GeometryConflict):
                    frame.geometry, frame.outcome = exc.geometry, "geometry_conflict"
                elif frame:
                    frame.outcome = "timeout"
            if isinstance(exc, ContentRecheck) and not (recheck_receiver or retrying):
                recheck_receiver = bound = exc.receiver
                previous_form = form
                reason += " · 将只读复核一次"
            elif (isinstance(exc, EditorConflict) and exc.detail in {EditorBlock.FIELD, EditorBlock.NULL_FIELD}
                  and after_entry and before_input and not (retrying or recheck_receiver)):
                reason += " · 等待搜索入口切换输入框"
            else:
                raise
        except (ModelError, SafetyViolation, ValidationError) as exc:
            if frame:
                frame.outcome = ("model_error" if isinstance(exc, ModelError) else
                                 "safety_rejected" if isinstance(exc, SafetyViolation) else "invalid_response")
            remaining()
            reason = ("独立审查调用失败" if isinstance(exc, ModelError) else
                      "独立审查安全条件未通过" if isinstance(exc, SafetyViolation) else "独立审查输出格式无效")
            if not before_input:
                reason = "搜索提交控件核验失败，未发送搜索。" + reason
            raise ChatHalted(reason + "。") from exc
        finally:
            if frame:
                frame.save(steps, before_input)
            steps.diagnose(" · ".join(filter(None, (status, reason))), monotonic() - start)
    may_retry = recheck_receiver is None
    form = probe(False)
    if not form and may_retry:
        changes.wait(.4)
        form = probe(True)
    if form:
        return form
    raise ChatHalted("搜索表单未通过核对。" + reason + "。")
