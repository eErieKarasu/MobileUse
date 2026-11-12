"""Task-independent visual facts. Exact-image cache, bounded calls, no input.

Model drafts cannot provide frame IDs, element keys, evidence or permissions.
Only this host adapter can bind those fields to the supplied PNG.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
import hashlib
import json
import re
import time
from typing import Literal, Protocol
from types import SimpleNamespace

from pydantic import Field, model_validator

from models.base import ModelError, Reply
from perception.observation import (CoordinateTransform, Evidence, FrameInfo, ObservationError,
                                    ObservationUncertainty, ScreenObservation, UncertainAspect, VisualElement)
from perception.screenshot import Screenshot
from perception.types import Box, Record


class FactElement(Record):
    role: Literal["button", "text", "icon", "dialog", "image", "container", "unknown"]
    name: str
    text: str | None
    bounds: Box
    enabled: bool | None
    occluded: bool | None


class DraftUncertainty(Record):
    scope: Literal["scene", "element", "region"]
    aspect: UncertainAspect
    element_index: int | None
    bounds: Box | None
    detail: str

    @model_validator(mode="after")
    def scoped(self):
        if len(self.detail) > 1000:
            raise ValueError("Uncertainty description exceeds limit")
        if ((self.scope == "scene" and (self.element_index is not None or self.bounds is not None)) or
            (self.scope == "element" and (self.element_index is None or self.element_index < 0 or self.bounds is not None)) or
            (self.scope == "region" and (self.element_index is not None or self.bounds is None))):
            raise ValueError("Draft uncertainty has inconsistent scope")
        return self


class FactDraft(Record):
    # No defaults: every wire field is required, null expresses uncertainty.
    description: str
    overlay_state: Literal["not_observed", "present", "unknown"]
    elements: list[FactElement]
    # Legacy strings remain global blockers when replaying old observations.
    uncertainties: list[DraftUncertainty | str]

    @model_validator(mode="after")
    def bounded(self):
        if len(self.elements) > 80 or len(self.uncertainties) > 30 or len(self.description) > 2000:
            raise ValueError("Observation draft exceeds limits")
        if any(len(e.name) > 300 or (e.text is not None and len(e.text) > 1000) for e in self.elements):
            raise ValueError("Observation element exceeds limits")
        if any(isinstance(s, str) and len(s) > 1000 for s in self.uncertainties):
            raise ValueError("Observation uncertainty exceeds limits")
        if any(isinstance(u, DraftUncertainty) and u.element_index is not None and
               u.element_index >= len(self.elements) for u in self.uncertainties):
            raise ValueError("Uncertainty index is outside the returned element array")
        return self


class FactModel(Protocol):
    def observe_facts(self, screen: Screenshot, schema: type, timeout: float) -> Reply: ...


class VisionBudget(Record):
    max_calls: int = Field(default=6, ge=1, le=100)
    max_seconds: float = Field(default=180, gt=0, le=3600)
    request_seconds: float = Field(default=45, gt=0, le=120)
    cache_size: int = Field(default=16, ge=0, le=128)


class VisionObservationProvider:
    id = "vision-facts-v1"

    def __init__(self, model_factory: Callable[[], FactModel], *, model_identity: str,
                 budget: VisionBudget | None = None, clock: Callable[[], float] = time.monotonic):
        if not model_identity.strip():
            raise ValueError("Vision observer requires a model identity")
        self.budget = VisionBudget.model_validate(budget or VisionBudget())
        self.fingerprint = self.id + ":" + hashlib.sha256(json.dumps({
            "model": model_identity, "schema": FactDraft.model_json_schema(), "prompt_version": 2,
        }, sort_keys=True).encode()).hexdigest()
        self._factory, self._model, self._clock = model_factory, None, clock
        self._started: float | None = None
        self._cache: OrderedDict[tuple, tuple[FactDraft, str]] = OrderedDict()
        self.calls = self.cache_hits = self.errors = 0
        self.latencies: list[int] = []
        self.usage: list[dict] = []
        self.failure_kinds: list[str] = []
        self.attempts: list[dict] = []

    def observe(self, screen: Screenshot) -> ScreenObservation:
        return self.observe_with_timeout(screen, self.budget.request_seconds)

    def observe_with_timeout(self, screen: Screenshot, timeout: float) -> ScreenObservation:
        started = self._clock()
        if self._started is None:
            self._started = started
        remaining = min(timeout, self.budget.request_seconds,
                        self.budget.max_seconds - (started - self._started))
        if remaining <= 0:
            raise ObservationError("Vision observation deadline exhausted")
        key = (screen.fingerprint, screen.width, screen.height)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            self.cache_hits += 1
            return self._bind(screen, *cached, elapsed_ms=0, cached=True)
        if self.calls >= self.budget.max_calls:
            raise ObservationError("Vision observation call budget exhausted")
        # A failed/invalid request consumes a call too. No automatic retries/fallback.
        self.calls += 1
        try:
            if self._model is None:
                self._model = self._factory()
            reply = self._model.observe_facts(screen, FactDraft, remaining)
            self.latencies.append(reply.latency_ms)
            # Only numeric counters, never arbitrary provider response fields.
            self.usage.append({k: v for k, v in reply.usage.items()
                               if k in {"prompt_tokens", "completion_tokens", "total_tokens"}
                               and type(v) is int and v >= 0})
            if self._clock() - started > remaining:
                raise ObservationError("Vision response arrived after observation deadline")
            draft = FactDraft.model_validate_json(reply.raw)
            observation = self._bind(screen, draft, reply.coordinate_space,
                                     elapsed_ms=max(0, (self._clock() - started) * 1000))
        except (ModelError, ValueError) as exc:
            self.errors += 1
            kind = "invalid_facts"
            if isinstance(exc, ModelError):
                status = re.fullmatch(r"Vision API HTTP (\d{3})", str(exc))
                kind = "http_" + status.group(1) if status else "model_" + type(exc.__cause__).__name__
            elif isinstance(exc, ObservationError):
                kind = "invalid_frame_or_deadline"
            self.failure_kinds.append(kind)
            self.attempts.append({"outcome": kind, "elapsed_ms": round((self._clock() - started) * 1000)})
            # Do not surface draft contents, provider bodies or credentials in logs.
            raise ObservationError("Vision observation failed: " + type(exc).__name__) from exc
        self.attempts.append({"outcome": "accepted", "elapsed_ms": round((self._clock() - started) * 1000)})
        if self.budget.cache_size:
            self._cache[key] = (draft, reply.coordinate_space)
            while len(self._cache) > self.budget.cache_size:
                self._cache.popitem(last=False)
        return observation

    def _bind(self, screen: Screenshot, draft: FactDraft, coordinates: str, *,
              elapsed_ms: float, cached: bool = False) -> ScreenObservation:
        frame = FrameInfo.from_screen(screen)
        if coordinates not in {"original_pixel", "normalized_1000"}:
            raise ObservationError("Undeclared vision coordinate space")
        transform = CoordinateTransform(view_width=1000, view_height=1000,
            viewport=Box(left=0, top=0, right=screen.width, bottom=screen.height))
        elements = []
        index_keys = {}
        occurrences: dict[str, int] = {}
        for index, item in sorted(enumerate(draft.elements), key=lambda pair:
                                  (pair[1].bounds.top, pair[1].bounds.left, pair[1].name)):
            bounds = transform.to_original(item.bounds, frame) if coordinates == "normalized_1000" else item.bounds
            # Identity is a host-generated association hint, not a semantic task label.
            signature = hashlib.sha256(json.dumps([item.role, item.name, item.text],
                                                  ensure_ascii=False).encode()).hexdigest()[:16]
            rank = occurrences.get(signature, 0)
            occurrences[signature] = rank + 1
            key = f"visual:{signature}:{rank}"
            index_keys[index] = key
            evidence = Evidence(source="vision", producer=self.fingerprint,
                frame_fingerprint=frame.fingerprint, region=bounds,
                detail="Model-reported visual fact; not independently verified")
            elements.append(VisualElement(id=f"{frame.fingerprint}:{key}", key=key, bounds=bounds,
                role=item.role, name=item.name, text=item.text, enabled=item.enabled,
                occluded=item.occluded, evidence=[evidence]))
        scoped = [ObservationUncertainty(scope=u.scope, aspect=u.aspect,
            element_key=index_keys[u.element_index] if u.element_index is not None else None,
            region=transform.to_original(u.bounds, frame) if u.bounds and coordinates == "normalized_1000" else u.bounds,
            detail=u.detail) for u in draft.uncertainties if isinstance(u, DraftUncertainty)]
        observation = ScreenObservation(frame=frame, observer_id=self.fingerprint,
            description=draft.description, uncertainties=[u for u in draft.uncertainties if isinstance(u, str)],
            uncertainty_items=scoped,
            overlay_state=draft.overlay_state, elements=elements,
            evidence=[Evidence(source="vision", producer=self.fingerprint,
                frame_fingerprint=frame.fingerprint, detail="Whole-frame observation")],
            diagnostics=["Exact-image cache rebound to this capture" if cached else "Visual keyframe"],
            elapsed_ms=elapsed_ms)
        observation.validate_for(screen)
        return observation

    def cached_observation(self, screen: Screenshot) -> ScreenObservation:
        """Fast path for callers that must not make a remote request.

        Changed pixels yield unknown, even if a target crop remains unchanged.
        """
        cached = self._cache.get((screen.fingerprint, screen.width, screen.height))
        if cached is None:
            return ScreenObservation(frame=FrameInfo.from_screen(screen), observer_id=self.fingerprint,
                diagnostics=["No exact-image facts; request a new keyframe"])
        self.cache_hits += 1
        return self._bind(screen, *cached, elapsed_ms=0, cached=True)

    def stats(self) -> dict:
        return {"calls": self.calls, "cache_hits": self.cache_hits, "errors": self.errors,
                "latency_ms": self.latencies, "usage": self.usage,
                "failure_kinds": self.failure_kinds,
                "attempts": self.attempts,
                "budget": self.budget.model_dump()}

    def close(self):
        if self._model is not None and hasattr(self._model, "close"):
            self._model.close()


def recheck_target(before: Screenshot, current: Screenshot, observation: ScreenObservation, key: str) -> dict:
    """Local pixel evidence only. Never promotes old semantics onto a new image."""
    observation.validate_for(before)
    element = observation.element(key)
    b = element.bounds
    inclusive = SimpleNamespace(left=b.left, top=b.top, right=b.right - 1, bottom=b.bottom - 1)
    delta = before.target_difference(current, inclusive, include_context=False)
    return {"target_key": key, "target_pixel_difference": delta,
            "target_pixels_unchanged": delta == 0,
            "whole_frame_identical": before.fingerprint == current.fingerprint and
                (before.width, before.height) == (current.width, current.height),
            "requires_keyframe": before.fingerprint != current.fingerprint or
                (before.width, before.height) != (current.width, current.height),
            "semantic_verdict": "unresolved"}
