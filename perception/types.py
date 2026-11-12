"""Pixel boxes and legacy template detections; general UI evidence is in observation.py."""
from __future__ import annotations

from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from perception.screenshot import Screenshot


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
