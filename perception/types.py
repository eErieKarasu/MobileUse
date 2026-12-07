"""Pixel boxes and legacy template detections; general UI evidence is in observation.py."""
from __future__ import annotations

from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from perception.screenshot import Screenshot


MAX_VISUAL_JITTER_PX = 12


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class Box(Record):
    model_config = ConfigDict(revalidate_instances="always")
    left: Annotated[int, Field(ge=0)]
    top: Annotated[int, Field(ge=0)]
    right: Annotated[int, Field(gt=0)]
    bottom: Annotated[int, Field(gt=0)]

    @model_validator(mode="after")
    def ordered(self):
        if self.right <= self.left or self.bottom <= self.top:
            raise ValueError("Box must have positive width and height")
        return self

    def fits(self, width: int, height: int) -> bool:
        return self.right <= width and self.bottom <= height

    @property
    def center(self) -> tuple[int, int]:
        return ((self.left + self.right - 1) // 2, (self.top + self.bottom - 1) // 2)

    def iou(self, other: Box) -> float:
        intersection = max(0, min(self.right, other.right) - max(self.left, other.left)) * max(
            0, min(self.bottom, other.bottom) - max(self.top, other.top))
        area = (self.right - self.left) * (self.bottom - self.top)
        other_area = (other.right - other.left) * (other.bottom - other.top)
        return intersection / (area + other_area - intersection)

    def supports_same_input(self, other: Box, points: tuple[tuple[int, int], ...] = (),
                            *, max_jitter: int = MAX_VISUAL_JITTER_PX) -> bool:
        """Bound visual measurement error and keep the original input inside both boxes."""
        dx = max(abs(self.left - other.left), abs(self.right - other.right))
        dy = max(abs(self.top - other.top), abs(self.bottom - other.bottom))
        width = min(self.right - self.left, other.right - other.left)
        height = min(self.bottom - self.top, other.bottom - other.top)
        # Use at most 1/12 of either dimension, capped in original pixels. IoU
        # also bounds combined translation and resizing in both dimensions.
        if dx > min(max_jitter, width // 12) or dy > min(max_jitter, height // 12):
            return False
        if (dx or dy) and self.iou(other) < .85:
            return False
        # Exclusive right/bottom. On a drifting axis, retain a margin as wide
        # as the measured error even on the less favorable of the two frames.
        return all(max(self.left, other.left) + dx <= x < min(self.right, other.right) - dx
                   and max(self.top, other.top) + dy <= y < min(self.bottom, other.bottom) - dy
                   for x, y in points)


class Detection(Record):
    candidate_id: str
    label: str
    score: Annotated[float, Field(ge=0, le=1)]
    bounds: Box
    template_id: str
    scale: float


class DetectionResult(Record):
    schema_version: Literal[1] = 1
    backend: str
    detector_fingerprint: str
    screenshot_fingerprint: str
    width: int
    height: int
    coordinate_space: Literal["original_pixel_xyxy_exclusive"] = "original_pixel_xyxy_exclusive"
    elapsed_ms: float
    truncated: bool
    detections: list[Detection]


class Detector(Protocol):
    def detect(self, screen: Screenshot) -> DetectionResult: ...
