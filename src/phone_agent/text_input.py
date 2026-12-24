"""Verbatim native search readback with optional local OCR."""
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, Callable

from perception.text import padded_text_bounds
from perception.types import Box
from phone_agent.events import ReadbackEvent
from phone_agent.search_visual import (
    ReadbackConflict, can_ocr_search_text, labelled_editor_text, native_bounds, native_editor_value, require,
)


READBACK_ISSUES = {
    "ambiguous_editor": "粘贴后无法唯一确认原搜索框，已停止提交。",
    "input_focus_lost": "粘贴后未能读到可用且聚焦的原生编辑框，已停止提交。",
    "window_changed": "粘贴后无法确认原来的搜索窗口，已停止提交。",
    "connection_changed": "粘贴后无法确认原输入接收框的系统连接，已停止提交。",
    "rotation_changed": "粘贴后无法确认原来的屏幕方向，已停止提交。",
    "receiver_changed": "粘贴后读到了聚焦的编辑框，但无法确认它与粘贴前的搜索框相同，已停止提交。",
    "input_value_changed": "已重新确认原搜索框，框内正文与完整原词不一致，已停止提交。",
    "unreadable_value": "已重新确认原搜索框，但未能读回完整原词，已停止提交。",
}


def query_matches(node, query: str) -> bool | None:
    if not node or node.showing_hint is True or native_editor_value(node) is None or labelled_editor_text(node) is not None:
        return None
    if node.text or node.showing_hint is False:
        return node.text == query
    return None


@dataclass
class SearchReadback:
    package: str
    query: str
    chat: Any
    steps: Any
    remaining: Callable[[], float]
    limits: Any
    reported: set[str] = field(default_factory=set)

    def record_readback(self, page, *, typed: bool, ocr_fallback: bool = False) -> None:
        node = page.native_receiver
        if not self.chat.on_search_readback or not node or not node.focused or node.password is not False or node.package != self.package:
            return
        matches = page.native_matches(self.query)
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
        record = dict(
            stage="POST_PASTE_READBACK" if typed else "EXISTING_QUERY_READBACK",
            source=page.read_source,
            event="ocr_fallback" if ocr_fallback else "android_read",
            package=self.package,
            text=node.text if node.text_present else None,
            hint=node.hint if node.hint_present else None,
            showing_hint=node.showing_hint,
            native_text_matches=matches,
            reason=reason,
        )
        if getattr(self.chat, "event_bus", None) is not None:
            self.steps.events.emit(ReadbackEvent(record=record))
            written = None
        else:
            written = self.chat.on_search_readback(record)
        if written is False and "readback_log_error" not in self.reported:
            self.steps.diagnose("本地 Android 搜索框原文日志未写入。", 0)
            self.reported.add("readback_log_error")

    def read_ocr(self, screen, node, *, prior=None, autocomplete: bool = False) -> bool:
        if not autocomplete and not can_ocr_search_text(node, self.query):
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
                require(monotonic() - screen.captured_at <= self.limits.max_observation_age_seconds, "本地读回截图已过期。")
                return True
        options = {"populated_autocomplete": True} if autocomplete else {}
        evidence = dict(
            source="local_ocr",
            stage="EXISTING_QUERY_READBACK" if autocomplete else "POST_PASTE_VERIFICATION",
            coordinate_space="original_pixel_xyxy_exclusive",
            android_input_rect=list(node.bounds),
        )
        span = self.chat.read_search_text(
            screen,
            native_bounds(node),
            self.remaining(),
            record_geometry=evidence.update,
            **options,
        )
        self.remaining()
        if span is None or span.text != self.query:
            evidence.update(
                failure_reason="ocr_unreadable" if span is None else "ocr_text_mismatch",
                expected_length=len(self.query),
                observed_length=len(span.text) if span else None,
            )
        self.steps.record_geometry(evidence, screen=screen)
        if span is None:
            return False
        require(monotonic() - screen.captured_at <= self.limits.max_observation_age_seconds, "本地读回截图已过期。")
        if span.text != self.query:
            raise ReadbackConflict(
                f"本地 OCR 读回 {len(span.text)} 个字符，目标 {len(self.query)} 个。文字与指定原词不一致，已停止提交。"
            )
        return True
