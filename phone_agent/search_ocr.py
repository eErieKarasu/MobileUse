"""Blind local text evidence from a previously bound Android editor."""
from functools import cached_property
import os
from pathlib import Path
import sys
from time import monotonic

from core.schemas import TargetBounds
from perception.screenshot import Screenshot
from perception.text import MacVisionTextBackend, TextSpan
from perception.types import Box
from phone_agent.search_region import accepts_editor


class SearchTextReader:
    @cached_property
    def backend(self):
        worker = Path(__file__).resolve().parents[1] / "tools" / "local-text-ocr"
        if sys.platform == "darwin" and worker.is_file() and os.access(worker, os.X_OK):
            try:
                return MacVisionTextBackend(worker)
            except (ValueError, OSError):
                pass
        try:
            from perception.rapid_text import RapidOcrTextBackend
            return RapidOcrTextBackend()
        except (ImportError, OSError, ValueError):
            return None

    def has_completions(self, screen, field, query, timeout, *, app_region=None):
        """Look for two distinct query completions on separate rows below a bound field."""
        deadline = monotonic() + timeout
        if (timeout <= 0 or not query or not accepts_editor(app_region, field)
                or not (0 <= field.left < field.right < screen.width and 0 <= field.top < field.bottom < screen.height)):
            return False
        top = field.bottom + 1
        height = top - field.top
        bottom = min(screen.height, top + 4 * height)
        if app_region and app_region.get("bounds"):
            bottom = min(bottom, app_region["bounds"][3] + 1)
        if top >= bottom or self.backend is None:
            return False
        region = Box(left=field.left, top=top, right=field.right + 1, bottom=bottom)
        try:
            lines = self.backend.recognize_region(screen, region, deadline - monotonic())
            lines.validate_for(screen)
        except (ValueError, OSError):
            return False
        rows = []
        for span in lines.spans:
            bounds = span.bounds
            # OCR includes a margin to the left of the editor, where suggestion labels can start.
            if (span.score < .5 or not span.text.startswith(query) or not span.text[len(query):].strip()
                    or bounds.top < top or bounds.bottom > bottom or bounds.left >= region.right
                    or bounds.right <= region.left):
                continue
            ink = TargetBounds(left=bounds.left, top=bounds.top, right=bounds.right - 1, bottom=bounds.bottom - 1)
            if not accepts_editor(app_region, ink):
                continue
            for previous in rows:
                separate = bounds.top >= previous.bounds.bottom or previous.bounds.top >= bounds.bottom
                aligned = abs(bounds.left - previous.bounds.left) <= height // 2
                if separate and aligned and previous.text != span.text:
                    return monotonic() <= deadline
            rows.append(span)
        return False

    def read(self, screen: Screenshot, field: TargetBounds, timeout: float, *, record_geometry=None,
             populated_autocomplete=False) -> TextSpan | None:
        """Read one complete text span. The caller establishes focus and rules out hints."""
        deadline = monotonic() + timeout
        if timeout <= 0 or not (0 <= field.left < field.right < screen.width and
                                0 <= field.top < field.bottom < screen.height):
            return None
        backend = self.backend
        budget = deadline - monotonic()
        if backend is None or budget <= 0:
            return None
        region = Box(left=field.left, top=field.top, right=field.right + 1, bottom=field.bottom + 1)
        try:
            result = backend.recognize_region(screen, region, budget)
            result.validate_for(screen)
        except (ValueError, OSError):
            return None
        if monotonic() > deadline:
            return None

        # recognize_region already cropped this frame to the field plus a small margin.
        # Never pick a matching substring from several readings in the crop.
        if record_geometry:
            record_geometry(dict(stage="EXISTING_QUERY_READBACK" if populated_autocomplete else "POST_PASTE_VERIFICATION",
                                 source="local_ocr", coordinate_space="original_pixel_xyxy_exclusive",
                                 android_input_rect=[region.left, region.top, region.right, region.bottom],
                                 reported_rects=[[s.bounds.left, s.bounds.top, s.bounds.right, s.bounds.bottom]
                                                 for s in result.spans],
                                 span_count=len(result.spans), screen_size=[screen.width, screen.height]))
        return result.spans[0] if len(result.spans) == 1 else None
