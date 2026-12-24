"""Public progress and dispatch receipts for one phone turn."""
from contextlib import contextmanager
import json
from typing import Literal

from phone_agent.control import ChatHalted
from phone_agent.decisions import SkillMove
from phone_agent.events import (
    ActionDispatchedEvent,
    EventBus,
    GeometryEvent,
    ReadbackEvent,
    StepEvent,
    TraceRecorder,
)
from phone_agent.timing import segment
from runtime.policy import InvalidGeometry, LowConfidence, SafetyViolation


_RISK_LABELS = {
    "irreversible": "不可逆操作",
    "resource_cost_unknown": "可能产生未知费用或资源消耗",
    "account_change": "涉及账号变更",
    "privacy": "涉及隐私内容",
    "permission": "涉及敏感授权",
    "obstructed": "目标被遮挡",
    "unknown": "存在未明确的风险",
}

_GEOMETRY_REASONS = {
    "Missing complete target bounding box": "模型未给出完整的目标区域框，无法确认操作位置，已停止操作。",
    "Invalid target bounding box": "模型给出的目标区域框无效或超出屏幕范围，已停止操作。",
    "Target bounding box is too small": "模型给出的目标区域框过小，无法安全定位，已停止操作。",
    "Tap falls outside its target bounding box": "模型给出的点击坐标不在目标区域框内，已停止操作。",
    "Coordinates outside screenshot": "模型给出的操作坐标超出当前屏幕范围，已停止操作。",
}

_POLICY_REASONS = {
    "Skill authorization rejected": "未能确认技能所需的完整授权，已停止操作。",
    "Action intersects a configured protected region": "操作位置落入已设置的受保护区域，已停止操作。",
    "Missing action target": "模型未说明这一步要操作的目标控件，已停止操作。",
    "Missing completion evidence": "模型未提供可核对的完成依据，已停止操作。",
    "Structured output does not match the authorized execution contract": "模型返回的操作格式不符合当前授权范围，已停止操作。",
}


def _format_risks(raw: str) -> str:
    items = [part.strip() for part in raw.split(",") if part.strip()]
    return "、".join(_RISK_LABELS.get(item, item) for item in items)


def explain_safety_violation(exc: SafetyViolation) -> str:
    """Turn a SafetyViolation into a clear Chinese explanation for the user."""
    if isinstance(exc, LowConfidence):
        if exc.confidence is not None and exc.min_confidence is not None:
            return f"模型对这一步把握不足（置信度 {exc.confidence:.2f}，低于要求 {exc.min_confidence:.2f}），已停止操作。"
        return "模型对这一步把握不足，低于安全置信度要求，已停止操作。"
    message = str(exc).strip()
    if isinstance(exc, InvalidGeometry):
        return _GEOMETRY_REASONS.get(message, "模型给出的操作位置或区域框无效，已停止操作。")
    if message.startswith("Planner reported risk:"):
        detail = _format_risks(message.removeprefix("Planner reported risk:").strip())
        return f"模型判断这一步存在风险（{detail}），已停止操作。" if detail else "模型判断这一步存在风险，已停止操作。"
    if message.startswith("Visual guard rejected action:"):
        detail = message.removeprefix("Visual guard rejected action:").strip()
        if detail and all(part.strip() in _RISK_LABELS for part in detail.split(",") if part.strip()):
            detail = _format_risks(detail)
        return f"独立视觉审查未批准这一步（{detail}），已停止操作。" if detail else "独立视觉审查未批准这一步，已停止操作。"
    if message in _POLICY_REASONS:
        return _POLICY_REASONS[message]
    return "我没能确认这一步的目标、位置或授权范围，已停止操作。"


_ACTION_TITLES = {"tap": "点击", "swipe": "滑动", "text": "输入文字", "back": "返回", "home": "返回桌面", "launch_app": "打开应用",
                  "recents": "显示最近任务", "wait": "等待画面", "finish": "核对完成结果", "stop": "停止操作", "ask": "需要你确认"}


def search_entry_proposal(reply, decision):
    """Keep only numeric geometry from the validated planner reply."""
    wire = json.loads(reply.raw)
    rect, args = wire["target_bounds"], wire["move"]["args"]
    return dict(reported_space=reply.coordinate_space, reported_rect=[rect[k] for k in ("left", "top", "right", "bottom")],
                reported_point=[args["x"], args["y"]], vision_rect_kind="entry",
                vision_entry_rect=list(decision.target_bounds.model_dump().values()),
                candidate_point=[decision.move.args.x, decision.move.args.y])


def dispatch_input(control, remaining, steps, context, send, *, move, target, expected,
                   receipt="设备已接收操作。", validate=None, purpose=None, observation=None):
    """Bind the effect before input. Record a receipt only when the tool returns."""
    action = dict(move=move, target=target, expected=expected, purpose=purpose or target)
    if observation is not None:
        action["observation"] = observation
    if steps is not None:
        fields = {"operation": target} if steps.current.get("action") == "search" else {}
        steps.update("executing", expected=expected, **fields)
    remaining()
    if validate is not None and not validate():
        return False
    # A last-moment form review can publish its own step while binding the receiver.
    # Restore the operation before dispatch so a concurrent stop retains its receipt.
    if steps is not None and steps.current.get("status") != "executing":
        steps.update("executing", expected=expected, **fields)
    remaining()
    control.dispatch(send)
    context.setdefault("actions", []).append(action)
    if steps is not None:
        steps.events.emit(ActionDispatchedEvent(action=action))
        if steps.current.get("action") == "search":
            steps.current["receipts"] = [*steps.current.get("receipts", []), target]
        steps.update("executed", evidence=receipt() if callable(receipt) else receipt)
    return True


class TurnSteps:
    def __init__(self, publish=None, *, on_search_geometry=None, on_search_review_frame=None,
                 event_bus: EventBus | None = None):
        self.publish = publish
        self.on_search_geometry = on_search_geometry
        self.on_search_review_frame = on_search_review_frame
        self.events = event_bus or EventBus()
        self._recorder: TraceRecorder | None = None
        if event_bus is None and (publish is not None or on_search_geometry is not None or on_search_review_frame is not None):
            self._recorder = TraceRecorder(
                on_step=publish,
                on_search_geometry=on_search_geometry,
                on_search_review_frame=on_search_review_frame,
            )
            self._recorder.attach(self.events)
        self.current = {}
        self.dispatched = None
        self.specific_expectation = True
        self.input_texts = set()

    def begin(self, number, action="observe", title="观察设备画面", **fields):
        self.current = dict(number=number, action=action, title=title, **fields)
        self.update("reviewing")

    def update(self, status, **fields):
        self.current.update(status=status, **fields)
        self.emit(self.current)

    def diagnose(self, reason: str, elapsed_seconds: float):
        """Append one host-authored observation without changing the input receipt."""
        attempt = dict(reason=self.display_text(reason), elapsed_ms=round(elapsed_seconds * 1000))
        if self.current.get("action") == "search":
            attempt["slot"] = segment(self.current)[0]
        self.current["attempts"] = [*self.current.get("attempts", []), attempt]
        self.emit(self.current)

    def record_geometry(self, measurements, *, screen=None, model_input=None, crop_offset=(0, 0),
                        crop_size=None, display_rotation=None, review_screen=None):
        self.events.emit(GeometryEvent(
            measurements=measurements,
            screen=screen,
            model_input=model_input,
            crop_offset=crop_offset,
            crop_size=crop_size,
            display_rotation=display_rotation,
            review_screen=review_screen,
        ))
        if measurements.get("frame_archive_status") == "write_failed":
            self.diagnose("本次搜索的诊断图未能写入本地磁盘。", 0)

    def record_readback(self, record):
        self.events.emit(ReadbackEvent(record=record))

    def record_search_entry(self, screen, reply, decision, outcome, *, control=None, review_screen=None,
                            review_candidate_point=None, dispatch_point=None, failure_reason=None, window_evidence=None):
        native_rect = None
        if control:
            left, top, right, bottom = control.bounds
            native_rect = [left, top, right - 1, bottom - 1]
        entry = dict(stage="SEARCH_ENTRY", source="visual_search_entry", review_outcome=outcome, failure_reason=failure_reason,
                     **search_entry_proposal(reply, decision), coordinate_space="original_pixel_xyxy_inclusive",
                     review_candidate_point=review_candidate_point if review_screen is not None else None,
                     dispatch_point=dispatch_point,
                     android_entry_rect=native_rect, window_evidence=window_evidence)
        self.record_geometry(entry, screen=screen, model_input=screen, review_screen=review_screen)
        return entry.get("frame_id")

    def record_native_search_check(self, reason_code, expected, observed, *,
                                   stage: Literal["PRE_PASTE_DISPATCH", "POST_PASTE_READBACK", "PRE_PASTE_TARGET_MATCH",
                                                  "POST_PASTE_TARGET_MATCH"] = "PRE_PASTE_DISPATCH",
                                   native_text_matches: bool | None = None, identity_status=None):
        """Record the evidence for a target comparison without field values or connection tokens."""
        def snapshot(page, editor):
            multi = getattr(page, "multi_window", None)
            return dict(editor_bounds=list(editor.bounds) if editor else None, focused=editor.focused if editor else None,
                        editor_count=getattr(page, "editor_count", None),
                        role=getattr(page, "search_role", None),
                        needs_review=getattr(page, "needs_review", None) if page and page.native_receiver else None,
                        multi_window=multi if editor or multi else None,
                        display_rotation=page.display_rotation if page else None,
                        window_known=bool(page and page.window is not None),
                        connection_known=bool(page and page.connection is not None))

        before = expected.native_receiver if expected else None
        after = (getattr(observed, "check_editor", None) or observed.native_receiver) if observed else None

        def matches(first, second):
            return first == second if first is not None and second is not None else None

        record = dict(
            stage=stage, source="android", failure_reason=reason_code,
            coordinate_space="original_pixel_xyxy_exclusive",
            expected=snapshot(expected, before), observed=snapshot(observed, after),
            same_path=before.path == after.path if before and after else None,
            same_resource_id=matches(before.resource_id or None, after.resource_id or None) if before and after else None,
            same_window=matches(expected.window, observed.window) if expected and observed else None,
            same_connection=matches(expected.connection, observed.connection) if expected and observed else None,
        )
        if identity_status:
            record["target_identity"] = identity_status
        if stage in {"POST_PASTE_READBACK", "POST_PASTE_TARGET_MATCH"}:
            record.update(
                same_package=before.package == after.package if before and after else None,
                same_class=before.class_name == after.class_name if before and after else None,
                same_parent_path=before.path[:-1] == after.path[:-1] if before and after else None,
                same_bounds=before.bounds == after.bounds if before and after else None,
                observed_showing_hint=after.showing_hint if after else None,
                native_text_matches=native_text_matches if after and isinstance(native_text_matches, bool) else None,
            )
        self.record_geometry(record)

    def emit(self, step):
        snapshot = step.copy()
        for key in ("title", "expected", "observation", "review", "evidence", "receipt"):
            if key in snapshot:
                snapshot[key] = self.display_text(snapshot[key])
        self.events.emit(StepEvent(step=snapshot))

    def display_text(self, value):
        # Remove longer inputs first so a shorter, overlapping input cannot expose its suffix.
        for text in sorted(self.input_texts, key=len, reverse=True):
            value = value.replace(text, "…")
        return value

    def candidate(self, decision):
        move = decision.move
        action = move.action
        inputs = move.input_texts() if isinstance(move, SkillMove) else ()
        if action == "text":
            inputs = (move.args.text,)
        for text in inputs:
            self.input_texts.add(text)
            if text.strip():
                self.input_texts.add(text.strip())
        if isinstance(move, SkillMove):
            self.update("reviewing", action="skill_authorization", title=f"核对授权 · {move.title}")
            return
        title = decision.step_title
        if title is None:
            title = _ACTION_TITLES[action]
            if action in {"tap", "swipe"} and decision.target.strip():
                title += " · " + decision.target.strip()
        expected = (decision.expected_change or "").strip()
        self.update("reviewing", action=action, title=title, observation=decision.observation,
                    **({"expected": expected} if expected else {}))

    def matches_dispatch(self, effect):
        return (self.dispatched and effect and effect.number == self.dispatched["number"] and effect.evidence.strip()
                and (self.specific_expectation or effect.outcome == "unclear"))

    def observe_dispatch(self, effect):
        if self.matches_dispatch(effect):
            self.emit({**self.dispatched, "effect": effect.outcome, "evidence": effect.evidence})
        self.dispatched = None

    @contextmanager
    def track(self, control):
        try:
            yield
        except Exception as exc:
            if self.current.get("status") == "verifying":
                self.update("interrupted" if control.stopped else "unverified")
            elif self.current.get("status") in {"reviewing", "executing"}:
                if isinstance(exc, SafetyViolation):
                    self.update("blocked", evidence=explain_safety_violation(exc))
                elif isinstance(exc, ChatHalted):
                    self.update("interrupted" if control.stopped else "unverified")
                elif self.current["status"] == "executing" and self.current["action"] != "wait":
                    self.update("failed", evidence="设备输入未返回成功回执，实际结果待确认。")
                else:
                    self.update("failed")
            raise
