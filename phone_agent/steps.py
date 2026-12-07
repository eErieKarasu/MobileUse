"""Public progress and dispatch receipts for one phone turn."""
from contextlib import contextmanager
import json
from typing import Literal

from phone_agent.control import ChatHalted
from runtime.policy import SafetyViolation


_ACTION_TITLES = {"tap": "点击", "swipe": "滑动", "text": "输入文字", "back": "返回", "home": "返回桌面", "launch_app": "打开应用",
                  "search": "搜索关键词", "wait": "等待画面", "finish": "核对完成结果", "stop": "停止操作"}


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
        fields = {"observation": target} if steps.current.get("action") == "search" else {}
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
        if steps.current.get("action") == "search":
            steps.current["receipts"] = [*steps.current.get("receipts", []), target]
        steps.update("executed", evidence=receipt)
    return True


class TurnSteps:
    def __init__(self, publish, *, on_search_geometry=None, on_search_review_frame=None):
        self.publish = publish
        self.on_search_geometry = on_search_geometry
        self.on_search_review_frame = on_search_review_frame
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
        self.current["attempts"] = [*self.current.get("attempts", []), attempt]
        self.emit(self.current)

    def record_geometry(self, measurements, *, screen=None, model_input=None, crop_offset=(0, 0),
                        crop_size=None, display_rotation=None, review_screen=None):
        capture = measurements.get("stage") in {"PRE_PASTE_VERIFICATION", "SEARCH_ENTRY"} or measurements.get("failure_reason")
        if capture and self.on_search_review_frame and screen is not None and (model_input is not None or measurements.get("source") == "local_ocr"):
            archive = self.on_search_review_frame(measurements, screen=screen, model_input=model_input,
                                                  crop_offset=crop_offset, crop_size=crop_size,
                                                  display_rotation=display_rotation,
                                                  **({"review_screen": review_screen} if review_screen is not None else {}))
            measurements.update(archive)
            if archive.get("frame_archive_status") == "write_failed":
                self.diagnose("本次搜索的诊断图未能写入本地磁盘。", 0)
        if self.on_search_geometry:
            self.on_search_geometry(measurements)

    def record_search_entry(self, screen, reply, decision, outcome, *, control=None, review_screen=None,
                            review_candidate_point=None, dispatch_point=None, failure_reason=None, window_evidence=None):
        if not (self.on_search_geometry or self.on_search_review_frame):
            return None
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
        if not self.on_search_geometry:
            return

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
        self.on_search_geometry(record)

    def emit(self, step):
        if self.publish is None:
            return
        snapshot = step.copy()
        for key in ("title", "expected", "observation", "review", "evidence"):
            if key in snapshot:
                snapshot[key] = self.display_text(snapshot[key])
        self.publish(snapshot)

    def display_text(self, value):
        # Remove longer inputs first so a shorter, overlapping input cannot expose its suffix.
        for text in sorted(self.input_texts, key=len, reverse=True):
            value = value.replace(text, "…")
        return value

    def candidate(self, decision):
        action = decision.move.action
        if action in {"text", "search"}:
            text = decision.move.args.query if action == "search" else decision.move.args.text
            self.input_texts.add(text)
            if text.strip():
                self.input_texts.add(text.strip())
        title = decision.step_title
        if title is None:
            title = _ACTION_TITLES[action]
            if action in {"tap", "swipe"} and decision.target.strip():
                title += " · " + decision.target.strip()
        expected = (decision.expected_change or "").strip()
        self.update("reviewing", action=action, title=title, observation=decision.observation,
                    **({"expected": expected} if expected else {}))

    def observe_dispatch(self, effect):
        if self.dispatched is None:
            return
        if (effect and effect.number == self.dispatched["number"] and effect.evidence.strip()
                and (self.specific_expectation or effect.outcome == "unclear")):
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
                    self.update("blocked", evidence="候选未通过安全检查，未执行。")
                elif isinstance(exc, ChatHalted):
                    self.update("interrupted" if control.stopped else "unverified")
                elif self.current["status"] == "executing" and self.current["action"] != "wait":
                    self.update("failed", evidence="设备输入未返回成功回执，实际结果待确认。")
                else:
                    self.update("failed")
            raise
