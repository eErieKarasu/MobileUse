"""Corroborate model proposals with current-frame OCR and visual references.

No task/page names, inferred enabled state, overlay clearance or input permission.
Text boxes remain text boxes; only complete-control references refine controls.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import time
from typing import Literal

from pydantic import Field, model_validator

from perception.observation import (Evidence, ObservationError, ObservationUncertainty,
                                    ScreenObservation, VisualElement)
from perception.resources import resource_file
from perception.screenshot import Screenshot
from perception.template import TemplateDetector
from perception.text import TextBackend, normalized_text
from perception.types import Box, Record


class VisualReference(Record):
    id: str
    role: Literal["button", "icon"]
    names: list[str] = Field(default_factory=list)
    texts: list[str] = Field(default_factory=list)
    enabled: bool | None = None
    bounds_kind: Literal["complete_control"]


class ReferenceManifest(Record):
    version: Literal[1]
    detector: str
    references: list[VisualReference]

    @model_validator(mode="after")
    def unique(self):
        if len({r.id for r in self.references}) != len(self.references):
            raise ValueError("Duplicate visual reference IDs")
        return self


class ReferenceLocator:
    def __init__(self, manifest: Path):
        self.config = ReferenceManifest.model_validate_json(manifest.read_text())
        self.detector = TemplateDetector(resource_file(manifest.parent, self.config.detector))
        ids = {r.id for r in self.config.references}
        # Distinct labels prevent detector NMS from concealing state conflicts.
        if ids != {s.id for s in self.detector.config.templates} or any(
                s.label != s.id for s in self.detector.config.templates):
            raise ValueError("Visual references must correspond to distinct detector labels")
        self.fingerprint = "reference-locator-v1:" + hashlib.sha256(
            (self.config.model_dump_json() + self.detector.fingerprint).encode()).hexdigest()

    def detect(self, screen: Screenshot):
        return self.detector.detect(screen)

    def match(self, element: VisualElement, detections):
        names = normalized_text(element.name)
        text = normalized_text(element.text or "")
        compatible = {r.id: r for r in self.config.references if r.role == element.role and
            ((names and names in {normalized_text(n) for n in r.names}) or
             (text and text in {normalized_text(t) for t in r.texts}))}
        candidates = [d for d in detections.detections if d.template_id in compatible and
                      d.bounds.iou(element.bounds) >= 0.2]
        if detections.truncated:
            return "ambiguous", None, None
        if len(candidates) != 1:
            return ("ambiguous" if candidates else "missing"), None, None
        detection = candidates[0]
        reference = compatible[detection.template_id]
        if reference.enabled is not None and element.enabled is not None and reference.enabled != element.enabled:
            return "state_conflict", None, None
        return "verified", detection, reference


class LocalGrounder:
    def __init__(self, text: TextBackend, references: ReferenceLocator | None = None,
                 *, minimum_text_score: float = 0.5):
        if not 0 <= minimum_text_score <= 1:
            raise ValueError("Invalid local text threshold")
        self.text, self.references = text, references
        self.minimum_text_score = minimum_text_score
        self.fingerprint = "local-grounder-v1:" + hashlib.sha256((text.fingerprint +
            (references.fingerprint if references else "no-references") + str(minimum_text_score)).encode()).hexdigest()
        self.last_report: dict = {}

    def refine(self, screen: Screenshot, observation: ScreenObservation, timeout: float) -> ScreenObservation:
        observation.validate_for(screen)
        if timeout <= 0:
            raise ObservationError("Local grounding deadline exhausted")
        started = time.monotonic()
        text = self.text.recognize(screen, timeout)
        text.validate_for(screen)
        detections = self.references.detect(screen) if self.references else None
        elements, rows = [], []
        uncertainties = list(observation.uncertainty_items)
        for element in observation.elements:
            bounds, evidence = element.bounds, list(element.evidence)
            attributes = dict(element.attributes)
            text_status, control_status = "not_applicable", "not_applicable"

            def doubt(aspect, detail):
                uncertainties.append(ObservationUncertainty(scope="element", aspect=aspect,
                    element_key=element.key, region=None, detail=detail))

            if element.role in {"text", "button"}:
                wanted = normalized_text(element.text or "")
                matching = [s for s in text.spans if wanted and normalized_text(s.text) == wanted and
                    s.score >= self.minimum_text_score and s.bounds.iou(element.bounds) > 0]
                crop_recognizer = getattr(self.text, "recognize_region", None)
                producer = text.producer
                if not matching and wanted and callable(crop_recognizer):
                    cropped = crop_recognizer(screen, element.bounds,
                        timeout - (time.monotonic() - started))
                    cropped.validate_for(screen)
                    matching = [s for s in cropped.spans if normalized_text(s.text) == wanted and
                        s.score >= self.minimum_text_score and s.bounds.iou(element.bounds) > 0]
                    producer = cropped.producer
                if len(matching) == 1:
                    span = matching[0]
                    text_status = "verified"
                    evidence.append(Evidence(source="ocr", producer=producer,
                        frame_fingerprint=screen.fingerprint, region=span.bounds, score=span.score,
                        detail="Current-frame visible text; OCR score is not an action probability"))
                    if element.role == "text":
                        bounds = span.bounds
                        attributes["local_bounds_kind"] = "text"
                else:
                    text_status = "ambiguous" if matching else "missing"
                    doubt("text", "Local OCR did not uniquely corroborate this visible text")
            if element.role in {"button", "icon"}:
                if self.references:
                    control_status, detection, reference = self.references.match(element, detections)
                else:
                    control_status, detection, reference = "not_calibrated", None, None
                if detection is not None:
                    bounds = detection.bounds
                    evidence.append(Evidence(source="template", producer=self.references.fingerprint,
                        frame_fingerprint=screen.fingerprint, region=bounds, score=detection.score,
                        detail="Current-frame complete-control visual reference: " + reference.id))
                    attributes["local_bounds_kind"] = "complete_control"
                else:
                    doubt("enabled" if control_status == "state_conflict" else "bounds",
                          "Complete control not corroborated locally: " + control_status)
            attributes.update(local_text_status=text_status, local_control_status=control_status)
            elements.append(VisualElement.model_validate({**element.model_dump(), "bounds": bounds,
                "attributes": attributes, "evidence": evidence}))
            rows.append({"key": element.key, "text_status": text_status, "control_status": control_status,
                "before_bounds": element.bounds.model_dump(), "after_bounds": bounds.model_dump()})
        elapsed = (time.monotonic() - started) * 1000
        if elapsed > timeout * 1000:
            raise ObservationError("Local grounding exceeded deadline")
        self.last_report = {"frame_fingerprint": screen.fingerprint, "elapsed_ms": elapsed,
            "ocr_elapsed_ms": text.elapsed_ms, "ocr_cached": text.cached, "ocr_spans": len(text.spans),
            "elements": rows, "overlay_reclassified": False, "enabled_state_promoted": False}
        result = ScreenObservation.model_validate({**observation.model_dump(),
            "observer_id": self.fingerprint + ":" + observation.observer_id,
            "elements": elements, "uncertainty_items": uncertainties,
            "elapsed_ms": observation.elapsed_ms + elapsed,
            "diagnostics": [*observation.diagnostics, "Local evidence does not clear whole-screen uncertainty"]})
        result.validate_for(screen)
        return result


class GroundedObservationProvider:
    id = "local-grounded-facts-v1"

    def __init__(self, observer, grounder: LocalGrounder, *, local_seconds: float = 10):
        if not 0 < local_seconds <= 30:
            raise ValueError("Local grounding budget must be in (0,30]")
        self.observer, self.grounder, self.local_seconds = observer, grounder, local_seconds
        self.fingerprint = self.id + ":" + hashlib.sha256(
            (observer.fingerprint + grounder.fingerprint + str(local_seconds)).encode()).hexdigest()
        self.reports = []

    def observe(self, screen):
        return self.observe_with_timeout(screen, 120)

    def observe_with_timeout(self, screen, timeout):
        started = time.monotonic()
        bounded = getattr(self.observer, "observe_with_timeout", None)
        raw = bounded(screen, timeout) if callable(bounded) else self.observer.observe(screen)
        remaining = min(self.local_seconds, timeout - (time.monotonic() - started))
        result = self.grounder.refine(screen, raw, remaining)
        self.reports.append(self.grounder.last_report)
        return ScreenObservation.model_validate({**result.model_dump(), "observer_id": self.fingerprint})

    def stats(self):
        return {"remote": self.observer.stats() if callable(getattr(self.observer, "stats", None)) else None,
                "local": self.reports}

    def close(self):
        if callable(getattr(self.observer, "close", None)):
            self.observer.close()
