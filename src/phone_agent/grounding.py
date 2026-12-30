"""Native + visual grounding, obstruction checks, and Guard review arbitration."""
from __future__ import annotations

from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from pydantic import ValidationError

from models.base import ModelError
from phone_agent.actions import (
    check_input_frames, dispatch_visual, read_device, read_decision, review_candidate, wait_for_step,
)
from phone_agent.control import ChatHalted
from phone_agent.decisions import PHONE_MODEL, SEARCH_ENTRY_MODEL, PhoneDecision
from phone_agent.search_controls import conflicting_action, entry_action_label, find_native_entry
from phone_agent.search_region import search_region
from phone_agent.search_visual import _window, native_bounds, same_control
from phone_agent.steps import dispatch_input, search_entry_proposal
from phone_agent.ui_actions import _current_tree
from phone_agent.ui_evidence import (
    _under, bind_tap, dismiss_icon, native_scroll, overlapping_controls, sensitive_action,
    sensitive_screen, unique_node, usable_point,
)
from runtime.policy import InvalidGeometry, LowConfidence, SafetyPolicy, SafetyViolation
from perception.freshness import FreshnessViolation


@dataclass(frozen=True)
class SearchEntrySource:
    package: str
    point: tuple[int, int]
    window: bytes | None
    navigation_control: bool
    control: Any = field(default=None, repr=False)
    page_signature: int | None = field(default=None, repr=False)
    measured: bool = False


class SearchEntryConflict(ChatHalted):
    """Android identified a different action at a proposed search-entry tap."""

    def __init__(self, reason, *, evidence=None):
        super().__init__(reason)
        self.evidence = evidence or {}

    @classmethod
    def obstruction(cls, evidence):
        reasons = {
            "system_bar": "位于系统栏",
            "outside_app_window": "落在应用可见区域之外",
            "covered_by_window": "被其他窗口覆盖",
            "different_focused_window": "没有对应的前台应用窗口",
        }
        x, y = evidence["point"]
        reason = reasons[evidence["failure_reason"]]
        detail = ""
        if evidence.get("bounds"):
            left, top, right, bottom = evidence["bounds"]
            detail = f"，安卓报告的区域从 ({left}, {top}) 到 ({right}, {bottom})"
        return cls(f"搜索入口点击点 ({x}, {y}) {reason}{detail}，需在应用内重新定位。", evidence=evidence)


def entry_page_signature(tree, control):
    """Require two disjoint landmarks outside the entry before comparing pages."""
    left, top, right, bottom = control.bounds
    landmarks = tuple(
        n for n in tree.nodes
        if (n.text or n.description)
        and not (_under(n, control) or _under(control, n))
        and (n.bounds[2] <= left or n.bounds[0] >= right or n.bounds[3] <= top or n.bounds[1] >= bottom)
    )
    if landmarks:
        lefts, tops, rights, bottoms = zip(*(node.bounds for node in landmarks))
        if min(rights) <= max(lefts) or min(bottoms) <= max(tops):
            return hash(landmarks)


def check_entry_points(device, package, points, region, remaining):
    if region:
        for x, y in points:
            area = region["bounds"]
            outside = area and not (area[0] <= x <= area[2] and area[1] <= y <= area[3])
            bar = next((b for b in region["excluded"] if b[0] <= x <= b[2] and b[1] <= y <= b[3]), None)
            if outside or bar:
                evidence = dict(
                    source=region["source"],
                    failure_reason="system_bar" if bar else "outside_app_window",
                    point=[x, y],
                    bounds=bar or area,
                    coordinate_space=region["coordinate_space"],
                )
                raise SearchEntryConflict.obstruction(evidence)
    observe = getattr(device, "search_entry_obstruction", None)
    if callable(observe):
        remaining()
        obstruction = observe(package, points)
        remaining()
        if obstruction:
            raise SearchEntryConflict.obstruction(obstruction)


def check_entry_actions(nodes, controls, points, bounds=None, *, all_owned=False):
    hit = {p for p, n in controls.items() if any(n.contains(*xy) for xy in points)}
    for node in nodes:
        path = node.path
        while path and path not in controls:
            path = path[:-1]
        if not node.enabled or path not in hit:
            continue
        if not all_owned and not (any(node.contains(*xy) for xy in points) or same_control(bounds, native_bounds(controls[path]))):
            continue
        if (
            node.checkable
            or node.class_name in {"android.widget.CheckBox", "android.widget.RadioButton", "android.widget.Switch"}
            or conflicting_action(node, entry=True)
            or (node.class_name != "android.widget.EditText" and any(entry_action_label(label) for label in (node.text, node.description)))
        ):
            raise SearchEntryConflict("Android 显示待点击位置用于其他操作，需重新定位搜索入口。")


def _entry_control(tree, controls, bounds):
    if not bounds or not tree or any(n.class_name == "android.widget.EditText" for n in tree.nodes):
        return None
    return unique_node(n for n in controls.values() if n.clickable and not n.checkable
                       and same_control(bounds, native_bounds(n))
                       and bounds.left <= n.center[0] <= bounds.right and bounds.top <= n.center[1] <= bounds.bottom
                       and usable_point(tree, n))


def search_entry_source(device, package, point, window, remaining, *, bounds=None):
    tree, _ = _current_tree(device, remaining, expected_package=package)
    nodes = tree.nodes if tree and tree.sole_package == package else ()
    controls = {n.path: n for n in nodes if n.enabled and (n.clickable or n.checkable)}
    control = _entry_control(tree, controls, bounds)
    points = (point, control.center) if control else (point,)
    check_entry_points(device, package, points, search_region(tree, package), remaining)
    check_entry_actions(nodes, controls, points, bounds)
    if control:
        return SearchEntrySource(package, control.center, window, True, control, entry_page_signature(tree, control))
    navigation = not any(n.class_name == "android.widget.EditText" for n in nodes) and any(
        n.clickable and usable_point(tree, n, point) for n in controls.values())
    return SearchEntrySource(package, point, window, navigation)


def dispatch_entry(device, chat, steps, context, remaining, package, *, reference=None, plan=None,
                   window=None, max_age=None, verify_source=None):
    """Dispatch a search-entry tap with a single native safety check."""
    evidence = dict(
        stage="SEARCH_ENTRY",
        source="native_search_entry",
        android_entry_rect=None,
        coordinate_space="original_pixel_xyxy_inclusive",
        android_candidate_space="android_xyxy_exclusive",
    )
    decision = None
    if plan:
        reply, decision = plan
        evidence.update(search_entry_proposal(reply, decision))
    args = {}
    source = bounds = None

    def resolve():
        nonlocal source, bounds
        tree, _ = _current_tree(device, remaining, expected_package=package)
        control = find_native_entry(tree, evidence)
        current_window = _window(device, package) if plan else None
        nodes = tree.nodes if tree and tree.sole_package == package else ()
        controls = {n.path: n for n in nodes if n.enabled and (n.clickable or n.checkable)}
        if control:
            bounds, point = native_bounds(control), control.center
            evidence.update(source="native_search_entry", android_entry_rect=list(bounds.model_dump().values()))
        elif decision is None:
            return False
        else:
            if evidence.get("android_selection") == "already_on_search_page":
                raise SearchEntryConflict("Android 已读到搜索编辑页，已停止入口点击。", evidence={"already_on_search_page": True})
            if window is not None and (window == b"" or current_window == b"" or current_window != window):
                raise SearchEntryConflict("定位后应用窗口发生变化，已停止入口点击。")
            if reference is not None and max_age is not None and monotonic() - reference.captured_at > max_age:
                raise SearchEntryConflict("定位截图已超过有效时间，需重新定位搜索入口。")
            evidence["source"] = "visual_search_entry"
            bounds = decision.target_bounds
            point = (decision.move.args.x, decision.move.args.y)
            control = _entry_control(tree, controls, bounds)
            if control:
                point = control.center
                evidence["android_entry_rect"] = list(native_bounds(control).model_dump().values())
            for candidate in evidence.get("android_candidates", ()):
                if candidate["reason"] in {"not_enabled_clickable_entry", "center_unavailable", "contains_other_action"}:
                    left, top, right, bottom = candidate["bounds"]
                    if left <= point[0] < right and top <= point[1] < bottom:
                        raise SearchEntryConflict("Android 显示该入口不可点击或与其他操作重叠。")
        check_entry_actions(nodes, controls, (point,), bounds, all_owned=decision is None)
        check_entry_points(device, package, (point,), search_region(tree, package), remaining)
        if (
            read_device(device, "foreground_package", remaining) != package
            or (window is not None and current_window and _window(device, package) != current_window)
        ):
            raise SearchEntryConflict("派发前搜索入口所在窗口已改变。")
        navigation = bool(control) or any(n.clickable and usable_point(tree, n, point) for n in controls.values())
        signature = entry_page_signature(tree, control) if control else None
        candidate_source = SearchEntrySource(
            package, point, current_window, navigation, control, signature, measured=not control,
        )
        if verify_source is not None:
            verify_source(candidate_source)
        args.update(x=point[0], y=point[1])
        source = candidate_source
        return True

    def send():
        tap = getattr(device, "tap_ui_target", None) if (evidence["source"] == "native_search_entry" and source.control) else None
        (tap or device.tap)(args["x"], args["y"])

    def entry_receipt():
        if not (decision and reference and bounds):
            return "设备已接收操作。"
        return (
            f"设备已接收入口点击。原图 {reference.width}×{reference.height} 像素，"
            f"点击点 ({args['x']}, {args['y']})，"
            f"定位框从 ({bounds.left}, {bounds.top}) 到 ({bounds.right}, {bounds.bottom})。"
        )

    try:
        sent = dispatch_input(
            chat.control, remaining, steps, context, send,
            move=dict(action="tap", args=args),
            target=decision.target if decision else "打开搜索入口",
            purpose="search_entry",
            expected="目标应用出现可核对焦点和内容的搜索框。" if decision else "出现目标应用的搜索编辑框。",
            receipt=entry_receipt,
            observation=decision.observation if decision else "",
            validate=resolve,
        )
        evidence["review_outcome"] = "dispatched" if sent else "unconfirmed"
        if sent:
            evidence["dispatch_point"] = list(source.point)
    except ChatHalted as exc:
        evidence.update(review_outcome="rejected", failure_reason=str(exc))
        if isinstance(exc, SearchEntryConflict) and exc.evidence:
            evidence["window_evidence"] = exc.evidence
        raise
    finally:
        steps.record_geometry(evidence, screen=reference, model_input=reference)
    if sent and reference and chat.on_target:
        chat.on_target(reference, *source.point, bounds, serial=getattr(getattr(device, "adb", None), "serial", None))
    return source, evidence.get("frame_id")


@dataclass(frozen=True)
class EntryLocationResult:
    status: str  # "entered" | "editor_ready" | "stopped"
    entry_source: SearchEntrySource | None = None
    entry_frame_id: str | None = None
    entry_receipt: dict | None = None
    reason: str = ""


def _policy_rejection_reason(exc: SafetyViolation) -> str:
    if isinstance(exc, LowConfidence):
        return "policy_low_confidence"
    if isinstance(exc, InvalidGeometry):
        return "policy_invalid_geometry"
    message = str(exc)
    if message.startswith("Planner reported risk:"):
        return "policy_planner_risk"
    if message == "Missing action target":
        return "policy_missing_target"
    if message == "Action intersects a configured protected region":
        return "policy_protected_region"
    if message == "Missing completion evidence":
        return "policy_missing_completion_evidence"
    return "policy_rejected"


def _record_entry_policy_rejection(steps, reference, reply, decision, policy, exc: SafetyViolation):
    entry = dict(
        stage="SEARCH_ENTRY",
        source="visual_search_entry",
        review_outcome="rejected",
        failure_reason=_policy_rejection_reason(exc),
        policy_error=type(exc).__name__,
        policy_detail=steps.display_text(str(exc)),
        action=decision.move.action,
        confidence=decision.confidence,
        min_confidence=policy.min_confidence,
        has_target=bool(decision.target.strip()),
        risks=[steps.display_text(risk) for risk in decision.risks],
    )
    if decision.move.action == "tap" and decision.target_bounds is not None:
        try:
            entry.update(search_entry_proposal(reply, decision), coordinate_space="original_pixel_xyxy_inclusive")
        except (KeyError, TypeError, ValueError):
            pass
    steps.record_geometry(entry, screen=reference, model_input=reference)


_OBSTRUCTED = "目标被遮挡或与其他控件重叠，请先处理最上层界面并保留已选条件。"


def review_action(ctx, state, reference, decision, purpose, *, fresh_reference=False):
    """Use independent local target evidence for ordinary navigation, otherwise ask the reviewer."""
    move, package = decision.move, state.package
    local = (package and package != "com.android.systemui" and not any(ctx.context["extra_forbidden"])
             and state.foreground_window() != b"" and not sensitive_action(decision.target))
    if local and move.action == "swipe" and native_scroll(state.ui_tree()[0], package, move.args):
        ctx.steps.current["review"] = "Android 已确认在同一可滚动列表内纵向滑动。"
        return reference, None, None
    target = None
    if move.action == "tap" and not decision.opens_app:
        tree, _ = state.ui_tree()
        point = move.args.x, move.args.y
        if tree and overlapping_controls(tree, point):
            raise FreshnessViolation("Overlapping controls", user_reason=_OBSTRUCTED)
        if local and decision.tap_purpose == "search_entry" and tree and tree.sole_package == package:
            entry = find_native_entry(tree, {})
            if entry and usable_point(tree, entry, point) and same_control(decision.target_bounds, native_bounds(entry)):
                check_entry_points(ctx.device, package, (point,), search_region(tree, package), ctx.remaining)
                ctx.steps.current["review"] = "Android 已确认点击位置对应唯一可用的搜索入口。"
                return reference, None, None
        target = bind_tap(tree, package or getattr(tree, "sole_package", None), decision.target, point=point)
        if local and decision.tap_purpose == "navigation":
            if target and target.role in {"toggle", "select", "selected"} and same_control(
                    decision.target_bounds, native_bounds(target.node)):
                if target.role == "selected":
                    raise FreshnessViolation("Already selected", user_reason="该选项已选中，请保留选择并继续后续操作。")
                if target.role == "toggle":
                    ctx.steps.current["review"] = "Android 已确认展开或收合控件。"
                    return reference, None, None
                ctx.steps.current["review"] = "Android 已确认单选筛选项。"
                return reference, None, target
            if target and target.locally_actionable and not target.node.checkable:
                ctx.steps.current["review"] = "Android 已确认唯一可用的导航控件。"
                return reference, None, target
            if (not sensitive_screen(tree, package) and (not tree or tree.sole_package == package)
                    and dismiss_icon(reference, decision, tree)):
                ctx.steps.current["review"] = "本地已识别弹窗关闭叉号。"
                return reference, None, None

    # Live binds the proposed action to an Android capture taken after inference.
    reviewed = reference if fresh_reference else ctx.capture()
    if (reference.width, reference.height) != (reviewed.width, reviewed.height):
        raise FreshnessViolation("Rotation", user_reason="屏幕尺寸或方向已改变。")
    context = dict(ctx.context, action_purpose=purpose, _reference_screen=reference)
    guard = review_candidate(ctx.guard, reviewed, decision, context, ctx.remaining)
    ctx.steps.current["review"] = guard.reason
    if move.action == "tap" and guard.risks == ["obstructed"] and guard.screen_safe and guard.resource == "none":
        raise FreshnessViolation("Obstructed target", user_reason=_OBSTRUCTED)
    return reviewed, guard, target


class Grounding:
    """Encapsulate visual + native entry localization, Guard review, and obstruction checks."""

    def __init__(self, policy: SafetyPolicy | None = None):
        self.policy = policy

    def locate_search_entry(
        self,
        ctx,
        *,
        package: str,
        query: str,
        retry_entry_source: SearchEntrySource | None = None,
        step_number: int | None = None,
        apps: Any = None,
    ) -> EntryLocationResult:
        policy = self.policy or SafetyPolicy(adapter=None)
        device, steps, context, remaining = ctx.device, ctx.steps, ctx.context, ctx.remaining
        limits = ctx.limits
        idle_rounds = 0
        previous = None

        def replan(reason: str, *, is_input: bool = True):
            outcome = "这一步未执行。" if is_input else "本次未能核验结果。"
            steps.update("skipped", evidence=reason + outcome)
            if idle_rounds > (limits.max_replans if is_input else min(1, limits.max_replans)):
                receipt = "此前已向设备发出操作。" if context.get("actions") else ""
                raise ChatHalted(receipt + reason + outcome + "已停止重试。")
            context["feedback"] = reason + outcome + "请根据新截图重新判断。"

        def model_failure(phase: str, error: Exception):
            remaining()
            if isinstance(error, ModelError):
                reason = f"{phase}时视觉模型请求失败。"
                if not error.retryable:
                    steps.update("unverified", evidence=reason)
                    raise ChatHalted(reason) from error
            else:
                reason = f"{phase}时模型回复格式无效。"
            replan(reason)

        def verify_retry(current, entry_flag):
            if retry_entry_source is not None and (not entry_flag or current != retry_entry_source):
                raise ChatHalted("再次定位未能确认先前的同一搜索入口，已停止点击。")

        def foreground():
            fg = read_device(device, "foreground_package", remaining)
            if fg:
                return fg
            tree, _ = _current_tree(device, remaining)
            return getattr(tree, "sole_package", None)

        first = step_number or steps.current.get("number") or 1
        for number in range(first, limits.max_steps + 1):
            if idle_rounds > limits.max_replans:
                raise ChatHalted("未能定位目标应用的搜索入口，已停止重试。")
            idle_rounds += 1
            remaining()
            steps.begin(number, "observe", "定位搜索入口", observation=context.get("feedback", ""))
            source = foreground()
            context["foreground_package"] = source
            locating = bool(source and source == package)

            plan_context = dict(context, stage="locate_search_entry")
            if locating and not context.get("pending_observation"):
                plan_context["_model_binding"] = SEARCH_ENTRY_MODEL
            else:
                plan_context.setdefault("_model_binding", PHONE_MODEL)

            state = ctx.screen_state(source)
            window_before_plan = state.foreground_window() if locating else None
            reference = ctx.capture()
            try:
                reply = ctx.model.decide(reference, plan_context, remaining())
                remaining()
                if reply.coordinate_space not in {"original_pixel", "normalized_1000"}:
                    raise ChatHalted("模型返回了无法识别的屏幕坐标。")
                decision = read_decision(PhoneDecision, reply, reference)
            except (ValidationError, ModelError) as exc:
                model_failure("定位搜索入口", exc)
                continue

            move = decision.move
            entry = move.action == "tap" and decision.tap_purpose != "navigation"
            steps.candidate(decision)

            if move.action in {"ask", "stop"}:
                steps.update("interrupted", evidence=decision.reason)
                return EntryLocationResult(status="stopped", reason=steps.display_text(decision.reason))

            try:
                policy.validate(decision, reference)
            except InvalidGeometry as exc:
                if locating and move.action == "tap":
                    replan("搜索入口的点击坐标或控件边界无效。")
                    continue
                _record_entry_policy_rejection(steps, reference, reply, decision, policy, exc)
                raise
            except SafetyViolation as exc:
                _record_entry_policy_rejection(steps, reference, reply, decision, policy, exc)
                raise

            if not (locating and entry and not decision.opens_app):
                verify_retry(None, False)

            if move.action == "text":
                if move.args.text != query:
                    replan("请核对目标应用和原搜索词。")
                    continue
                return EntryLocationResult(status="editor_ready")

            if move.action == "finish":
                replan("需要先核对原搜索词、提交回执和结果页。")
                continue

            if move.action == "launch_app" and apps is not None:
                task = apps.resolve(move.args.app_name)
                if source and task.package == source:
                    replan("这个应用已在前台，请定位目标应用的搜索入口。")
                    continue
                if not apps.can_launch(task):
                    context["visual_app_hint"] = dict(name=task.name, direct_launch_available=False)
                    replan("系统启动工具无法唯一定位这个应用，请根据当前画面选择可见入口。")
                    continue
                apps.open(task, decision)
                context.pop("pending_observation", None)
                context.pop("feedback", None)
                return EntryLocationResult(status="editor_ready")

            if entry and not locating:
                if not decision.opens_app or decision.tap_purpose == "search_entry":
                    replan("未确认搜索入口属于目标应用，请重新定位。")
                    continue
                entry = False

            if entry and not decision.opens_app:
                try:
                    current, frame_id = dispatch_entry(
                        device, ctx.chat, steps, context, remaining, package,
                        reference=reference,
                        plan=(reply, decision),
                        window=window_before_plan,
                        max_age=limits.max_observation_age_seconds,
                        verify_source=lambda s: verify_retry(s, True),
                    )
                except SearchEntryConflict as exc:
                    if exc.evidence.get("already_on_search_page"):
                        return EntryLocationResult(status="editor_ready")
                    if exc.evidence:
                        context["rejected_search_entry"] = exc.evidence
                    replan(str(exc))
                    continue
                context.pop("rejected_search_entry", None)
                steps.observe_dispatch(decision.observed_effect)
                context.pop("pending_observation", None)
                context.pop("feedback", None)
                return EntryLocationResult(
                    status="entered",
                    entry_source=current,
                    entry_frame_id=frame_id,
                    entry_receipt=steps.current.copy(),
                )

            if move.action == "tap" and decision.opens_app and locating:
                replan("目标应用已在前台，请核对当前页面中的控件。")
                continue

            if move.action == "wait":
                wait_for_step(ctx, decision, reference)
                continue

            purpose = "navigation" if locating and move.action == "tap" else move.action
            window = window_before_plan
            try:
                reviewed, guard, _ = review_action(ctx, state, reference, decision, purpose)
                if guard:
                    policy.validate_guard(guard)
                latest = ctx.capture()
                check_input_frames(reference, reviewed, latest, decision, guard, limits,
                                   navigation=locating and move.action == "tap")
            except FreshnessViolation as exc:
                replan(exc.user_reason)
                continue

            steps.observe_dispatch(decision.observed_effect)
            context.pop("pending_observation", None)
            context.pop("feedback", None)

            try:
                dispatch_visual(ctx, state, decision, latest, previous=previous,
                                expected=decision.expected_change or "在新画面中核对本次操作的效果。",
                                purpose=purpose, foreground=foreground, window=window)
            except FreshnessViolation as exc:
                replan(exc.user_reason)
                continue

            previous = move, latest
            idle_rounds = 0

            # Navigation tap (e.g. closing an overlay): wait briefly and continue locating entry.
            ctx.changes.wait(min(limits.settle_seconds, remaining()))
        raise ChatHalted("操作已达到本次步数上限。")
