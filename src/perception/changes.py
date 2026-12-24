"""Generic, shadow-only change evidence. There is deliberately no allow/safe flag.

Pixel motion is never classified as harmless background. Semantic descriptions
come only from frame-bound observations and remain evidence for independent review.
"""
from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Literal

from PIL import Image, ImageChops, ImageStat
from pydantic import Field

from perception.observation import FrameInfo, ObservationError, ScreenObservation
from perception.screenshot import Screenshot
from perception.types import Box, Record


ChangeKind = Literal["geometry_changed", "provider_changed", "scene_evidence_changed", "overlay_observed",
                     "uncertainty_changed",
                     "element_appeared", "element_disappeared", "element_moved", "element_properties_changed",
                     "target_pixels_changed", "unexplained_visual_change"]


class ChangeEvent(Record):
    kind: ChangeKind
    element_key: str | None = None
    before_bounds: Box | None = None
    after_bounds: Box | None = None
    changed_fields: list[str] = Field(default_factory=list)
    related_elements: list[str] = Field(default_factory=list)
    difference: float | None = None


class ChangeReport(Record):
    version: Literal[1] = 1
    mode: Literal["shadow"] = "shadow"
    before: FrameInfo
    after: FrameInfo
    before_observer: str
    after_observer: str
    events: list[ChangeEvent]
    target_status: Literal["not_specified", "stable_evidence", "changed", "missing", "unresolved"]
    target_pixel_difference: float | None = None
    unresolved: list[str] = Field(default_factory=list)


class ChangeAnalyzer:
    def __init__(self, *, tile_threshold: float = 0.02, target_threshold: float = 0.015):
        if not (0 <= tile_threshold <= 1 and 0 <= target_threshold <= 1):
            raise ValueError("Invalid diagnostic change thresholds")
        self.tile_threshold, self.target_threshold = tile_threshold, target_threshold

    def analyze(self, before_screen: Screenshot, after_screen: Screenshot,
                before: ScreenObservation, after: ScreenObservation, *,
                target_key: str | None = None, target_bounds: Box | None = None) -> ChangeReport:
        before.validate_for(before_screen)
        after.validate_for(after_screen)
        if after.frame.captured_at < before.frame.captured_at:
            raise ObservationError("Change frames are out of order")
        common = dict(before=before.frame, after=after.frame,
                      before_observer=before.observer_id, after_observer=after.observer_id)
        events, unresolved = [], []
        target_status = "unresolved" if target_key or target_bounds else "not_specified"
        if (before.frame.width, before.frame.height) != (after.frame.width, after.frame.height):
            return ChangeReport(**common, events=[ChangeEvent(kind="geometry_changed")],
                target_status=target_status, unresolved=["Geometry changed; no coordinate association was attempted"])
        same_provider = before.observer_id == after.observer_id
        if not same_provider:
            events.append(ChangeEvent(kind="provider_changed"))
            unresolved.append("Element keys cannot be associated across observation providers")
        if (before.scene_id, before.scene_status) != (after.scene_id, after.scene_status):
            events.append(ChangeEvent(kind="scene_evidence_changed"))
        if (before.uncertainties, before.uncertainty_items) != (after.uncertainties, after.uncertainty_items):
            events.append(ChangeEvent(kind="uncertainty_changed"))
        if before.scene_status != "known" or after.scene_status != "known":
            unresolved.append("Scene identity is not established in both frames")
        if after.overlay_state == "present":
            events.append(ChangeEvent(kind="overlay_observed"))
        if after.overlay_state == "unknown":
            unresolved.append("Overlay state has not been established")
        old = {e.key: e for e in before.elements}
        new = {e.key: e for e in after.elements}
        # A disappeared/covered target still has an old region worth checking.
        # Do not lose that pixel evidence when the new provider cannot find it.
        if target_bounds is None and target_key in old:
            target_bounds = old[target_key].bounds
        changed, missing = set(), set()
        if same_provider:
            for key in sorted(old.keys() | new.keys()):
                if key not in old:
                    events.append(ChangeEvent(kind="element_appeared", element_key=key, after_bounds=new[key].bounds))
                elif key not in new:
                    events.append(ChangeEvent(kind="element_disappeared", element_key=key, before_bounds=old[key].bounds))
                    missing.add(key)
                else:
                    a, b = old[key], new[key]
                    if a.bounds != b.bounds:
                        events.append(ChangeEvent(kind="element_moved", element_key=key,
                                                   before_bounds=a.bounds, after_bounds=b.bounds))
                        changed.add(key)
                    fields = [name for name in ("role", "name", "text", "enabled", "occluded", "attributes")
                              if getattr(a, name) != getattr(b, name)]
                    if fields:
                        events.append(ChangeEvent(kind="element_properties_changed", element_key=key,
                            before_bounds=a.bounds, after_bounds=b.bounds, changed_fields=fields))
                        changed.add(key)
            if target_key:
                if target_key in missing or target_key not in new:
                    target_status = "missing"
                elif target_key in old:
                    target_status = "changed" if target_key in changed else "stable_evidence"
                    if old[target_key].enabled is None or new[target_key].enabled is None:
                        unresolved.append("Target enabled state is not fully observed")
                    if new[target_key].occluded is True:
                        target_status = "changed"
                    if before.uncertain_for({target_key}) or after.uncertain_for({target_key}):
                        target_status = "unresolved"
                        unresolved.append("Target or whole-scene uncertainty remains unresolved")
                    if target_bounds is None:
                        target_bounds = old[target_key].bounds
                    elif target_bounds != old[target_key].bounds:
                        target_status = "unresolved"
                        unresolved.append("Declared target bounds do not match the associated element")
        target_delta = None
        if target_bounds is not None:
            if not target_bounds.fits(before.frame.width, before.frame.height):
                raise ObservationError("Diagnostic target is outside its frame")
            bounds = SimpleNamespace(left=target_bounds.left, top=target_bounds.top,
                                     right=target_bounds.right - 1, bottom=target_bounds.bottom - 1)
            target_delta = before_screen.target_difference(after_screen, bounds, include_context=False)
            if target_delta > self.target_threshold:
                events.append(ChangeEvent(kind="target_pixels_changed", element_key=target_key,
                    before_bounds=target_bounds, after_bounds=target_bounds, difference=target_delta))
                if target_status not in {"missing", "unresolved"}:
                    target_status = "changed"
            if not target_key:
                unresolved.append("Pixel target has no associated semantic element")
        for box, difference in self._pixel_regions(before_screen, after_screen):
            related = [key for key, element in new.items() if self._intersects(box, element.bounds)]
            events.append(ChangeEvent(kind="unexplained_visual_change", after_bounds=box,
                                       related_elements=related, difference=difference))
        if any(e.kind == "unexplained_visual_change" for e in events):
            unresolved.append("Pixel changes require semantic interpretation; motion is not background permission")
        return ChangeReport(**common, events=events, target_status=target_status,
                            target_pixel_difference=target_delta, unresolved=unresolved)

    @staticmethod
    def _intersects(a: Box, b: Box) -> bool:
        return max(a.left, b.left) < min(a.right, b.right) and max(a.top, b.top) < min(a.bottom, b.bottom)

    def _pixel_regions(self, before: Screenshot, after: Screenshot) -> list[tuple[Box, float]]:
        scale = min(1.0, 256 / max(before.width, before.height))
        width, height = max(1, round(before.width * scale)), max(1, round(before.height * scale))
        delta = ImageChops.difference(before.image().resize((width, height), Image.Resampling.BOX),
                                     after.image().resize((width, height), Image.Resampling.BOX))
        tile = 8
        scores = {}
        for y in range(0, height, tile):
            for x in range(0, width, tile):
                patch = delta.crop((x, y, min(x + tile, width), min(y + tile, height)))
                score = sum(ImageStat.Stat(patch).mean) / (3 * 255)
                if score > self.tile_threshold:
                    scores[(x // tile, y // tile)] = score
        regions = []
        unseen = set(scores)
        while unseen:
            start = min(unseen)
            unseen.remove(start)
            component, todo = [start], [start]
            while todo:
                x, y = todo.pop()
                for point in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                    if point in unseen:
                        unseen.remove(point)
                        component.append(point)
                        todo.append(point)
            xs, ys = [p[0] for p in component], [p[1] for p in component]
            box = Box(left=math.floor(min(xs) * tile * before.width / width),
                      top=math.floor(min(ys) * tile * before.height / height),
                      right=min(before.width, math.ceil((max(xs) + 1) * tile * before.width / width)),
                      bottom=min(before.height, math.ceil((max(ys) + 1) * tile * before.height / height)))
            regions.append((box, max(scores[p] for p in component)))
        return regions
