"""Local multi-scale template detector. Scores are similarity, not probabilities."""
from __future__ import annotations

import hashlib
import math
import time
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import Field, model_validator

from perception.screenshot import Screenshot
from perception.types import Box, Detection, DetectionResult, Record


class TemplateSpec(Record):
    id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]+$", max_length=100)]
    label: Annotated[str, Field(min_length=1, max_length=100)]
    image: str
    threshold: Annotated[float, Field(gt=0, le=1)] = 0.95
    scales: Annotated[list[float], Field(min_length=1, max_length=20)] = [1.0]
    roi: Box | None = None

    @model_validator(mode="after")
    def check_scales(self):
        if any(not math.isfinite(s) or not 0.1 <= s <= 4 for s in self.scales):
            raise ValueError("Template scales must be between 0.1 and 4")
        return self


class TemplateConfig(Record):
    version: Literal[1] = 1
    backend: Literal["template"] = "template"
    nms_iou: Annotated[float, Field(gt=0, lt=1)] = 0.3
    max_detections: Annotated[int, Field(ge=1, le=100)] = 30
    templates: Annotated[list[TemplateSpec], Field(min_length=1, max_length=100)]

    @model_validator(mode="after")
    def unique_ids(self):
        if len({t.id for t in self.templates}) != len(self.templates):
            raise ValueError("Template IDs must be unique")
        return self


class TemplateDetector:
    def __init__(self, manifest: Path):
        try:
            import cv2
            import numpy as np
        except ImportError as exc:
            raise ValueError("Detection requires: pip install -r requirements-vision.txt") from exc
        self.cv2, self.np = cv2, np
        manifest = manifest.resolve()
        try:
            raw = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ValueError("Invalid template manifest YAML") from exc
        self.config = TemplateConfig.model_validate(raw)
        digest = hashlib.sha256(self.config.model_dump_json().encode())
        self.templates = []
        for spec in self.config.templates:
            image_path = (manifest.parent / spec.image).resolve()
            if not image_path.is_relative_to(manifest.parent):
                raise ValueError("Template images must be inside the manifest directory")
            screen = Screenshot.from_png(image_path.read_bytes())
            if screen.width < 4 or screen.height < 4:
                raise ValueError("Template must be at least 4 x 4 pixels")
            array = np.array(screen.image())
            if float(array.astype(np.float32).std(axis=(0, 1)).max()) < 2:
                raise ValueError("Template needs visual detail; flat colors are ambiguous")
            digest.update(spec.id.encode())
            digest.update(screen.fingerprint.encode())
            self.templates.append((spec, array))
        self.fingerprint = digest.hexdigest()

    def detect(self, screen: Screenshot) -> DetectionResult:
        started = time.perf_counter()
        cv2, np = self.cv2, self.np
        source = np.array(screen.image())
        candidates = []
        truncated = False
        for spec, template in self.templates:
            roi = spec.roi or Box(left=0, top=0, right=screen.width, bottom=screen.height)
            if not roi.fits(screen.width, screen.height):
                raise ValueError("Template ROI is outside this screenshot")
            region = source[roi.top:roi.bottom, roi.left:roi.right]
            for scale in sorted(set(spec.scales)):
                width, height = round(template.shape[1] * scale), round(template.shape[0] * scale)
                if min(width, height) < 4 or width > region.shape[1] or height > region.shape[0]:
                    continue
                resized = cv2.resize(template, (width, height), interpolation=cv2.INTER_LINEAR)
                scores = 1 - cv2.matchTemplate(region, resized, cv2.TM_SQDIFF_NORMED)
                scores = np.nan_to_num(scores, nan=-1.0, posinf=-1.0, neginf=-1.0)
                # Bound work on ambiguous images; expose truncation instead of hiding it.
                for _ in range(self.config.max_detections + 1):
                    _, score, _, (x, y) = cv2.minMaxLoc(scores)
                    if score < spec.threshold:
                        break
                    box = Box(left=x + roi.left, top=y + roi.top,
                              right=x + roi.left + width, bottom=y + roi.top + height)
                    candidates.append((float(min(1, score)), spec, scale, box))
                    # Suppress exactly those equal-size windows whose IoU exceeds the threshold.
                    x0, x1 = max(0, x - width + 1), min(scores.shape[1], x + width)
                    y0, y1 = max(0, y - height + 1), min(scores.shape[0], y + height)
                    intersection = (height - np.abs(np.arange(y0, y1) - y))[:, None] * (
                        width - np.abs(np.arange(x0, x1) - x))[None, :]
                    overlap = intersection / (2 * width * height - intersection)
                    patch = scores[y0:y1, x0:x1]
                    patch[overlap > self.config.nms_iou] = -1
                else:
                    truncated = True
        selected = []
        for score, spec, scale, box in sorted(candidates, key=lambda c: (-c[0], c[1].id, c[3].top, c[3].left)):
            if any(d.label == spec.label and d.bounds.iou(box) > self.config.nms_iou for d in selected):
                continue
            if len(selected) >= self.config.max_detections:
                truncated = True
                break
            identity = f"{screen.fingerprint}:{self.fingerprint}:{spec.id}:{box.model_dump_json()}:{scale}"
            selected.append(Detection(candidate_id=hashlib.sha256(identity.encode()).hexdigest()[:24],
                                      label=spec.label, score=score, bounds=box,
                                      template_id=spec.id, scale=scale))
        return DetectionResult(backend="opencv_template_sqdiff", detector_fingerprint=self.fingerprint,
                               screenshot_fingerprint=screen.fingerprint, width=screen.width,
                               height=screen.height, elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
                               truncated=truncated, detections=selected)
