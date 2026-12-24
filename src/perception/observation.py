"""Application-independent observations. Evidence describes pixels/UI, never policy.

All element boxes are in the current screenshot's original pixels with exclusive
right/bottom edges. A stable provider key assists association; it is not proof
that an element retained its meaning, price, visibility or identity.
"""
from __future__ import annotations

import math
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import ConfigDict, Field, model_validator

from perception.screenshot import Screenshot
from perception.types import MAX_VISUAL_JITTER_PX, Box, Record


class ObservationError(ValueError):
    pass


class ObservationRecord(Record):
    model_config = ConfigDict(revalidate_instances="always")


class FrameInfo(ObservationRecord):
    fingerprint: Annotated[str, Field(min_length=1)]
    width: Annotated[int, Field(gt=0)]
    height: Annotated[int, Field(gt=0)]
    captured_at: float

    @classmethod
    def from_screen(cls, screen: Screenshot) -> "FrameInfo":
        return cls(fingerprint=screen.fingerprint, width=screen.width,
                   height=screen.height, captured_at=screen.captured_at)


class Evidence(ObservationRecord):
    source: Literal["template", "ocr", "ui_tree", "vision", "image"]
    producer: Annotated[str, Field(min_length=1)]
    frame_fingerprint: str
    region: Box | None = None
    score: Annotated[float, Field(ge=0, le=1)] | None = None
    detail: str = ""


class VisualElement(ObservationRecord):
    id: Annotated[str, Field(min_length=1)]
    key: Annotated[str, Field(min_length=1)]
    bounds: Box
    role: Literal["button", "text", "icon", "dialog", "image", "container", "unknown"] = "unknown"
    name: str = ""
    text: str | None = None
    enabled: bool | None = None
    occluded: bool | None = None
    attributes: dict[str, str] = Field(default_factory=dict)
    evidence: Annotated[list[Evidence], Field(min_length=1)]

    def input_mismatch(self, other: VisualElement, points: tuple[tuple[int, int], ...],
                       *, max_jitter: int = MAX_VISUAL_JITTER_PX) -> str | None:
        """Explain why the original input no longer applies, preserving its coordinates."""
        for field in ("key", "role", "name", "text", "enabled", "occluded", "attributes"):
            if getattr(self, field) != getattr(other, field):
                return f"Target semantic evidence changed for {self.key}: {field}"
        if not self.bounds.supports_same_input(other.bounds, points, max_jitter=max_jitter):
            return f"Target {self.key} cannot retain input {points} within bounds {self.bounds} -> {other.bounds}"
        if self.bounds == other.bounds:
            return None
        # A UI tree reports layout coordinates. Only locally measured pixels
        # can explain jitter, and the same anchor must be present on both frames.
        original, latest = self._local_anchors(), other._local_anchors()
        if not original or original.keys() != latest.keys():
            return f"Shifted target {self.key} lacks matching local visual evidence"
        if any(box.iou(latest[key]) < .6 for key, box in original.items()):
            return f"Local visual evidence moved within target {self.key}"
        return None

    def _local_anchors(self) -> dict[tuple[str, str, str], Box]:
        anchors = {}
        for e in self.evidence:
            if e.source == "ui_tree":
                return {}
            if (e.source in {"ocr", "template", "image"} and e.detail
                    and e.region is not None and e.region.iou(self.bounds) > 0):
                key = (e.source, e.producer, e.detail)
                if key in anchors:
                    return {}  # Two indistinguishable anchors cannot identify this control.
                anchors[key] = e.region
        return anchors


UncertainAspect = Literal["identity", "text", "bounds", "enabled", "occluded", "overlay", "other"]


class ObservationUncertainty(ObservationRecord):
    scope: Literal["scene", "element", "region"]
    aspect: UncertainAspect
    element_key: str | None
    region: Box | None
    detail: str

    @model_validator(mode="after")
    def scoped(self):
        if ((self.scope == "scene" and (self.element_key is not None or self.region is not None)) or
            (self.scope == "element" and (not self.element_key or self.region is not None)) or
            (self.scope == "region" and (self.element_key is not None or self.region is None))):
            raise ValueError("Uncertainty must have exactly its declared scope")
        return self


class ScreenObservation(ObservationRecord):
    schema_version: Literal[1] = 1
    frame: FrameInfo
    observer_id: Annotated[str, Field(min_length=1)]
    scene_id: str | None = None
    scene_status: Literal["known", "unknown", "ambiguous"] = "unknown"
    overlay_state: Literal["not_observed", "present", "unknown"] = "unknown"
    description: str = ""
    uncertainties: list[str] = Field(default_factory=list)
    uncertainty_items: list[ObservationUncertainty] = Field(default_factory=list)
    coordinate_space: Literal["original_pixel_xyxy_exclusive"] = "original_pixel_xyxy_exclusive"
    elements: list[VisualElement] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    diagnostics: list[str] = Field(default_factory=list)
    elapsed_ms: Annotated[float, Field(ge=0)] = 0

    @model_validator(mode="after")
    def coherent_frame(self):
        if self.scene_status == "known" and (not self.scene_id or self.scene_id == "unknown"):
            raise ValueError("A known scene needs a provider-defined scene ID")
        if len({e.key for e in self.elements}) != len(self.elements):
            raise ValueError("Ambiguous element keys")
        if len({e.id for e in self.elements}) != len(self.elements):
            raise ValueError("Duplicate frame element IDs")
        for element in self.elements:
            if not element.bounds.fits(self.frame.width, self.frame.height):
                raise ValueError("Element is outside its observation frame")
        keys = {e.key for e in self.elements}
        for uncertainty in self.uncertainty_items:
            if uncertainty.element_key is not None and uncertainty.element_key not in keys:
                raise ValueError("Uncertainty refers to a missing element")
            if uncertainty.region and not uncertainty.region.fits(self.frame.width, self.frame.height):
                raise ValueError("Uncertainty is outside its observation frame")
        for evidence in [*self.evidence, *(x for e in self.elements for x in e.evidence)]:
            if evidence.frame_fingerprint != self.frame.fingerprint:
                raise ValueError("Evidence belongs to another screenshot")
            if evidence.region and not evidence.region.fits(self.frame.width, self.frame.height):
                raise ValueError("Evidence region is outside its observation frame")
        return self

    def validate_for(self, screen: Screenshot) -> None:
        # Revalidate even host-created/model_copy instances before using them.
        try:
            ScreenObservation.model_validate(self)
        except ValueError as exc:
            raise ObservationError("Invalid observation contract") from exc
        if self.frame != FrameInfo.from_screen(screen):
            raise ObservationError("Observation is not bound to the exact current frame")

    def element(self, key: str) -> VisualElement:
        matches = [e for e in self.elements if e.key == key]
        if len(matches) != 1:
            raise ObservationError("Missing or ambiguous element: " + key)
        return matches[0]

    def controls_at(self, x: int, y: int) -> list[VisualElement]:
        return [e for e in self.elements if e.role in {"button", "icon"}
                and e.bounds.left <= x < e.bounds.right and e.bounds.top <= y < e.bounds.bottom]

    @property
    def classified_scene(self) -> str:
        return self.scene_id if self.scene_status == "known" else "unknown"

    def uncertain_for(self, keys: set[str]) -> bool:
        """Task dependency check; unscoped/scene/overlay doubts always block.

        A task supplies all facts it relies on, not only its intended target.
        This is not a whole-screen safety assessment.
        """
        if self.uncertainties:
            return True
        bounds = [self.element(key).bounds for key in keys]
        return any(u.scope == "scene" or u.aspect == "overlay" or
                   (u.scope == "element" and u.element_key in keys) or
                   (u.scope == "region" and any(u.region.iou(b) > 0 for b in bounds))
                   for u in self.uncertainty_items)


@runtime_checkable
class ObservationProvider(Protocol):
    id: str
    fingerprint: str

    def observe(self, screen: Screenshot) -> ScreenObservation: ...


class PixelObserver:
    """Minimal frame identity for shadow analysis when no structured provider runs."""
    id = "pixels-v1"
    fingerprint = "pixels-v1"

    def observe(self, screen: Screenshot) -> ScreenObservation:
        return ScreenObservation(frame=FrameInfo.from_screen(screen), observer_id=self.id,
                                 diagnostics=["No structured UI evidence available"])


class CoordinateTransform(ObservationRecord):
    """Explicit crop/resize transform supplied by a provider; never guessed."""
    view_width: Annotated[int, Field(gt=0)]
    view_height: Annotated[int, Field(gt=0)]
    viewport: Box

    def to_original(self, bounds: Box, frame: FrameInfo) -> Box:
        if not bounds.fits(self.view_width, self.view_height) or not self.viewport.fits(frame.width, frame.height):
            raise ObservationError("Coordinate transform is outside its declared image")
        v = self.viewport
        sx, sy = (v.right - v.left) / self.view_width, (v.bottom - v.top) / self.view_height
        return Box(left=v.left + math.floor(bounds.left * sx), top=v.top + math.floor(bounds.top * sy),
                   right=v.left + math.ceil(bounds.right * sx), bottom=v.top + math.ceil(bounds.bottom * sy))
