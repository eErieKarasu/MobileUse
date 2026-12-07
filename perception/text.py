"""Local OCR contracts and a read-only macOS Vision worker adapter."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import io
import json
import math
from pathlib import Path
import platform
import subprocess
import time
import unicodedata
from typing import Literal, Protocol

from pydantic import Field, model_validator

from perception.observation import FrameInfo, ObservationError
from perception.screenshot import Screenshot
from perception.types import Box, Record


def normalized_text(value: str) -> str:
    """Normalize layout whitespace, preserving costs, quantities and glyphs."""
    result = "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if not c.isspace())
    while len(result) > 1 and result[-1] in "。.!！" and not result[-2].isdigit():
        result = result[:-1]
    return result


class TextSpan(Record):
    text: str
    bounds: Box
    score: float = Field(ge=0, le=1)


class TextResult(Record):
    frame: FrameInfo
    producer: str
    spans: list[TextSpan]
    elapsed_ms: float = Field(ge=0)
    cached: bool = False
    diagnostics: list[str] = Field(default_factory=list)

    def validate_for(self, screen: Screenshot):
        TextResult.model_validate_json(self.model_dump_json())
        if self.frame != FrameInfo.from_screen(screen) or any(
                not s.bounds.fits(screen.width, screen.height) for s in self.spans):
            raise ObservationError("OCR evidence is not bound to the current frame")


class TextBackend(Protocol):
    fingerprint: str
    def recognize(self, screen: Screenshot, timeout: float) -> TextResult: ...


def padded_text_bounds(screen: Screenshot, bounds: Box) -> tuple[int, int, int, int]:
    """Original-frame pixels used for a local OCR crop (right and bottom exclusive)."""
    if not bounds.fits(screen.width, screen.height):
        raise ObservationError("OCR crop is outside screenshot")
    pad = max(8, round(min(bounds.right - bounds.left, bounds.bottom - bounds.top) * 0.15))
    return (max(0, bounds.left - pad), max(0, bounds.top - pad),
            min(screen.width, bounds.right + pad), min(screen.height, bounds.bottom + pad))


def recognize_text_region(backend: TextBackend, screen: Screenshot, bounds: Box, timeout: float) -> TextResult:
    """Crop and enlarge, then bind the OCR boxes to the original frame."""
    from perception.observation import CoordinateTransform

    started = time.monotonic()
    left, top, right, bottom = padded_text_bounds(screen, bounds)
    crop = Box(left=left, top=top, right=right, bottom=bottom)
    image = screen.image().crop((left, top, right, bottom))
    scale = min(3, 1600 / max(image.size))
    image = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    cropped = Screenshot.from_png(buffer.getvalue())
    result = backend.recognize(cropped, timeout - (time.monotonic() - started))
    result.validate_for(cropped)
    transform = CoordinateTransform(view_width=cropped.width, view_height=cropped.height, viewport=crop)
    frame = FrameInfo.from_screen(screen)
    mapped = TextResult(frame=frame, producer=backend.fingerprint + ":crop-resize",
        spans=[TextSpan(text=s.text, bounds=transform.to_original(s.bounds, frame), score=s.score)
               for s in result.spans], elapsed_ms=(time.monotonic() - started) * 1000, cached=result.cached,
        diagnostics=result.diagnostics)
    mapped.validate_for(screen)
    return mapped


class _Span(Record):
    text: str
    score: float = Field(ge=0, le=1)
    left: float = Field(ge=0, le=1)
    top: float = Field(ge=0, le=1)
    right: float = Field(ge=0, le=1)
    bottom: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def bounded(self):
        if self.left >= self.right or self.top >= self.bottom or not self.text or len(self.text) > 5000:
            raise ValueError("Invalid OCR span")
        return self


class _WorkerReply(Record):
    version: Literal[1]
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    revision: int = Field(gt=0)
    coordinate_space: Literal["normalized_top_left_xyxy"]
    spans: list[_Span] = Field(max_length=2000)


def _clip_subpixel_roundoff(data, width, height):
    """Intersect at most one pixel of detector border roundoff with the PNG canvas.

    Larger excursions, invalid types, geometry and every other field still go
    through the original strict parser. This never expands a text/control box.
    """
    clipped = 0
    if not isinstance(data,dict) or data.get('width') != width or data.get('height') != height:
        return data,clipped
    spans = data.get('spans')
    if not isinstance(spans,list):
        return data,clipped
    for span in spans:
        if not isinstance(span,dict):continue
        for key,extent in (('left',width),('right',width),('top',height),('bottom',height)):
            value = span.get(key)
            if type(value) not in (int,float) or not math.isfinite(value):continue
            if -1/extent <= value < 0:
                span[key] = 0.0;clipped += 1
            elif 1 < value <= 1+1/extent:
                span[key] = 1.0;clipped += 1
    return data,clipped


class MacVisionTextBackend:
    """Sends only PNG bytes to an explicitly built local executable; no shell."""
    def __init__(self, executable: Path, *, cache_size: int = 8):
        executable = executable.resolve()
        if not executable.is_file() or not 0 <= cache_size <= 128:
            raise ValueError("Build the local OCR worker before enabling it")
        self.executable = executable
        self.fingerprint = "macvision-text-v2:" + hashlib.sha256(executable.read_bytes() +
            platform.mac_ver()[0].encode()).hexdigest()
        self.cache_size = cache_size
        self._cache: OrderedDict[tuple, tuple[list[TextSpan],list[str]]] = OrderedDict()
        self.calls = self.cache_hits = 0

    def recognize(self, screen: Screenshot, timeout: float) -> TextResult:
        if timeout <= 0:
            raise ObservationError("Local OCR deadline exhausted")
        started = time.monotonic()
        key = (screen.fingerprint, screen.width, screen.height)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            self.cache_hits += 1
            return TextResult(frame=FrameInfo.from_screen(screen), producer=self.fingerprint,
                              spans=cached[0],diagnostics=cached[1], elapsed_ms=0, cached=True)
        self.calls += 1
        try:
            process = subprocess.run([str(self.executable)], input=screen.png, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=min(timeout, 30), check=False)
        except subprocess.TimeoutExpired as exc:
            raise ObservationError("Local OCR timed out") from exc
        except OSError as exc:
            raise ObservationError("Local OCR worker unavailable") from exc
        if process.returncode or len(process.stdout) > 2_000_000:
            raise ObservationError("Local OCR worker failed")
        try:
            data,clipped = _clip_subpixel_roundoff(json.loads(process.stdout),screen.width,screen.height)
            reply = _WorkerReply.model_validate(data)
        except ValueError as exc:
            raise ObservationError("Invalid local OCR reply") from exc
        if (reply.width, reply.height) != (screen.width, screen.height):
            raise ObservationError("Local OCR returned a different image size")
        if time.monotonic() - started > timeout:
            raise ObservationError("Local OCR response arrived after deadline")
        spans = [TextSpan(text=s.text, score=s.score, bounds=Box(
            left=math.floor(s.left * screen.width), top=math.floor(s.top * screen.height),
            right=math.ceil(s.right * screen.width), bottom=math.ceil(s.bottom * screen.height)))
            for s in reply.spans]
        result = TextResult(frame=FrameInfo.from_screen(screen), producer=self.fingerprint,
            spans=spans, elapsed_ms=(time.monotonic() - started) * 1000,
            diagnostics=[f'Clipped {clipped} subpixel OCR border coordinate(s) to the PNG canvas'] if clipped else [])
        result.validate_for(screen)
        if self.cache_size:
            self._cache[key] = (spans,result.diagnostics)
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)
        return result

    def recognize_region(self, screen: Screenshot, bounds: Box, timeout: float) -> TextResult:
        return recognize_text_region(self, screen, bounds, timeout)
