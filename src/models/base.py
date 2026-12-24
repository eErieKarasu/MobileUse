from __future__ import annotations
from dataclasses import dataclass
from typing import Protocol
from core.schemas import Decision
from perception.screenshot import Screenshot

class ModelError(RuntimeError):
    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


class ModelTimeout(ModelError):
    """The provider exceeded its request timeout."""


class ModelResponseError(ModelError):
    """The provider replied without a usable response body."""


@dataclass
class Reply:
    raw: str
    latency_ms: int
    usage: dict
    coordinate_space: str = "original_pixel"


class VisionModel(Protocol):
    def decide(self, screen: Screenshot, context: dict, timeout: float) -> Reply: ...
    def review(self, screen: Screenshot, decision: Decision, context: dict, timeout: float) -> Reply: ...


class GoalPlanningModel(VisionModel, Protocol):
    def plan_task(self, screen: Screenshot, context: dict, timeout: float) -> Reply: ...


class DeferredVisionModel:
    """Resolve remote configuration only when a bound workflow needs a call."""
    def __init__(self, factory):
        self.factory = factory
        self.model = None

    def _get(self):
        if self.model is None:
            try:
                self.model = self.factory()
            except ValueError as exc:
                raise ModelError(str(exc)) from exc
        return self.model

    @property
    def supports_text_planning(self):
        return getattr(self._get(), "supports_text_planning", False)

    def decide(self, screen, context, timeout):
        return self._get().decide(screen, context, timeout)

    def plan_task(self, screen, context, timeout):
        return self._get().plan_task(screen, context, timeout)

    def review(self, screen, decision, context, timeout):
        return self._get().review(screen, decision, context, timeout)

    def review_text(self, context, prompt, schema, timeout):
        return self._get().review_text(context, prompt, schema, timeout)

    def close(self):
        if self.model is not None:
            self.model.close()
