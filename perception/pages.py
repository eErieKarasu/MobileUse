"""Evidence-only page recognition for explicitly calibrated screenshot layouts.

Template matches locate anchors, not permissions. The independent guard and
freshness gates still decide whether a proposed action may be dispatched.
"""
from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Annotated, Literal

import yaml
from PIL import Image
from pydantic import Field, model_validator

from perception.screenshot import Screenshot
from perception.template import TemplateDetector
from perception.types import Box, Record
from perception.resources import resource_file


PageName = Annotated[str, Field(min_length=1, max_length=200)]


class TargetSpec(Record):
    label: str
    anchor: str
    # Offsets relative to the anchor's exclusive xyxy box. They cover the whole
    # control/evidence, which can be larger than the stable template glyph.
    offsets: Annotated[list[int], Field(min_length=4, max_length=4)]


class PageSpec(Record):
    page: PageName
    required: Annotated[list[str], Field(min_length=2)]
    targets: Annotated[list[TargetSpec], Field(min_length=1)]
    reference: str
    max_layout_difference: Annotated[float, Field(gt=0, le=0.2)] = 0.12

    @model_validator(mode="after")
    def distinct_anchors(self):
        if len(set(self.required)) != len(self.required):
            raise ValueError("Page anchors must be distinct")
        if len({t.label for t in self.targets}) != len(self.targets):
            raise ValueError("Page target labels must be distinct")
        if any(t.anchor not in self.required for t in self.targets):
            raise ValueError("Target anchors must be required page anchors")
        return self


class PageManifest(Record):
    version: Literal[1] = 1
    width: Annotated[int, Field(gt=0)]
    height: Annotated[int, Field(gt=0)]
    # Columns outside the game content, measured in layout-thumbnail pixels.
    layout_left_inset: Annotated[int, Field(ge=0)] = 0
    detector: str
    pages: Annotated[list[PageSpec], Field(min_length=1)]


class VisualTarget(Record):
    label: str
    bounds: Box
    match_score: Annotated[float, Field(ge=0, le=1)]


class PageCandidate(Record):
    page: PageName
    matched: list[str]
    missing: list[str]
    ambiguous: list[str]
    layout_difference: float | None = None
    accepted: bool = False
    targets: list[VisualTarget] = Field(default_factory=list)


class PageObservation(Record):
    page: PageName = "unknown"
    screenshot_fingerprint: str
    recognizer_fingerprint: str
    targets: list[VisualTarget] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    layout_difference: float | None = None
    reason: str
    elapsed_ms: float = 0
    candidates: list[PageCandidate] = Field(default_factory=list)

    def target(self, label: str) -> VisualTarget:
        matches = [t for t in self.targets if t.label == label]
        if len(matches) != 1:
            raise ValueError("Missing or ambiguous visual target: " + label)
        return matches[0]


class PageRecognizer:
    def __init__(self, manifest: Path, *, detector_factory=TemplateDetector):
        root = manifest.resolve().parent
        self.config = PageManifest.model_validate(yaml.safe_load(manifest.read_text()))
        if len({p.page for p in self.config.pages}) != len(self.config.pages):
            raise ValueError("Duplicate page definitions")
        self.detector = detector_factory(resource_file(root, self.config.detector))
        labels = {t.label for t in self.detector.config.templates}
        if any(p.page == "unknown" for p in self.config.pages):
            raise ValueError("'unknown' is reserved for unclassified observations")
        digest = hashlib.sha256(("page-recognizer-v2:" + self.config.model_dump_json()).encode())
        digest.update(self.detector.fingerprint.encode())
        self.references = {}
        for page in self.config.pages:
            if not set(page.required) <= labels:
                raise ValueError("Unknown required page anchor")
            with Image.open(resource_file(root, page.reference)) as source:
                reference = source.convert("RGB")
            if reference.width > 512 or reference.height > 512:
                raise ValueError("Layout references must be thumbnails, at most 512 x 512")
            if self.config.layout_left_inset >= reference.width:
                raise ValueError("Layout left inset must leave game content visible")
            self.references[page.page] = reference
            digest.update(reference.tobytes())
        self.fingerprint = digest.hexdigest()
        self._cache: dict[str, PageObservation] = {}

    def observe(self, screen: Screenshot) -> PageObservation:
        if screen.fingerprint in self._cache:
            return self._cache[screen.fingerprint]
        started = time.perf_counter()
        common = dict(screenshot_fingerprint=screen.fingerprint,
                      recognizer_fingerprint=self.fingerprint)
        if (screen.width, screen.height) != (self.config.width, self.config.height):
            return PageObservation(**common, reason="Unsupported screenshot size or orientation")
        detections = self.detector.detect(screen)
        hits = {}
        for detection in detections.detections:
            hits.setdefault(detection.label, []).append(detection)
        candidates = []
        diagnostics = []
        if not detections.truncated:
            for page in self.config.pages:
                matched = [label for label in page.required if len(hits.get(label, [])) == 1]
                missing = [label for label in page.required if not hits.get(label)]
                ambiguous = [label for label in page.required if len(hits.get(label, [])) > 1]
                targets = []
                for spec in page.targets:
                    if len(hits.get(spec.anchor, [])) != 1:
                        continue
                    hit = hits[spec.anchor][0]
                    a, b, c, d = spec.offsets
                    box = Box(left=hit.bounds.left + a, top=hit.bounds.top + b,
                              right=hit.bounds.right + c, bottom=hit.bounds.bottom + d)
                    if not box.fits(screen.width, screen.height):
                        raise ValueError("Full page target is outside screenshot")
                    targets.append(VisualTarget(label=spec.label, bounds=box, match_score=hit.score))
                if missing or ambiguous:
                    diagnostics.append(PageCandidate(page=page.page, matched=matched,
                        missing=missing, ambiguous=ambiguous, targets=targets))
                    continue
                layout = self._layout_difference(screen, self.references[page.page])
                accepted = layout <= page.max_layout_difference
                diagnostics.append(PageCandidate(page=page.page, matched=matched, missing=[], ambiguous=[],
                    layout_difference=layout, accepted=accepted, targets=targets))
                if not accepted:
                    continue
                candidates.append(PageObservation(**common, page=page.page, targets=targets,
                    evidence=page.required, layout_difference=layout,
                    reason="Required anchors and calibrated layout matched"))
        result = candidates[0] if len(candidates) == 1 else PageObservation(**common,
            reason="Missing/ambiguous anchors, changed layout, or truncated detections")
        result = result.model_copy(update={"elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
                                           "candidates": diagnostics})
        if len(self._cache) >= 8:
            self._cache.pop(next(iter(self._cache)))
        self._cache[screen.fingerprint] = result
        return result

    def _layout_difference(self, screen: Screenshot, reference: Image.Image) -> float:
        # This is a separate, conservative page-recognition test. It does not
        # replace or change the original full-resolution freshness thresholds.
        from PIL import ImageChops, ImageStat
        delta = ImageChops.difference(screen.image().resize(reference.size), reference)
        left = self.config.layout_left_inset
        return max(sum(ImageStat.Stat(delta.crop((max(x, left), y, min(x + 16, delta.width),
                                                 min(y + 16, delta.height)))).mean) / (3 * 255)
                   for y in range(0, delta.height, 16) for x in range(0, delta.width, 16) if x + 16 > left)
