"""Contracts shared by all application workflows and registered adapters."""
from __future__ import annotations

from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import Field, JsonValue

from core.schemas import Decision, StrictModel
from perception.observation import ObservationError, ObservationProvider, ScreenObservation
from perception.types import Box, Record


class WorkflowViolation(ValueError):
    pass


class TaskIdentity(StrictModel):
    game_id: str
    package: str
    task_id: str

    def key(self) -> tuple[str, str, str]:
        return self.game_id, self.package, self.task_id


class ObserverBinding(StrictModel):
    id: Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")]
    resource: str | None = None
    parameters: dict[str, JsonValue] = Field(default_factory=dict)


class WorkflowBinding(StrictModel):
    id: Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")]
    perception: ObserverBinding
    parameters: dict[str, JsonValue] = Field(default_factory=dict)


class ActionEffect(Record):
    action: str
    before: str
    after: str
    status: Literal["transition_verified", "no_effect", "unexpected"]
    screenshot_fingerprint: str


def validate_target_continuity(before: ScreenObservation, current: ScreenObservation,
                               key: str, decision: Decision, *, tolerance: int = 0) -> None:
    """The original decision must still land on the same current control."""
    if (before.observer_id != current.observer_id or
            (before.frame.width, before.frame.height) != (current.frame.width, current.frame.height)):
        raise WorkflowViolation("Target provider or geometry changed")
    try:
        old, new = before.element(key), current.element(key)
    except ObservationError as exc:
        raise WorkflowViolation(str(exc)) from exc
    bounds = decision.target_bounds
    if bounds is None:
        raise WorkflowViolation("Target evidence has no complete action bounds")
    expected = Box(left=bounds.left, top=bounds.top, right=bounds.right + 1, bottom=bounds.bottom + 1)
    if old.bounds != expected or any(abs(getattr(new.bounds, edge) - getattr(expected, edge)) > tolerance
                                    for edge in ("left", "top", "right", "bottom")):
        raise WorkflowViolation("Complete target moved or no longer matches the candidate")
    move = decision.move
    points = [(move.args.x, move.args.y)] if move.action == "tap" else (
        [(move.args.x1, move.args.y1), (move.args.x2, move.args.y2)] if move.action == "swipe" else [])
    if any(not (new.bounds.left <= x < new.bounds.right and new.bounds.top <= y < new.bounds.bottom)
           for x, y in points):
        raise WorkflowViolation("Input no longer falls within the current target")
    if before.uncertain_for({key}) or current.uncertain_for({key}):
        raise WorkflowViolation("Target or whole-scene uncertainty is unresolved")
    if any(getattr(old, field) != getattr(new, field)
           for field in ("role", "name", "text", "enabled", "occluded", "attributes")):
        raise WorkflowViolation("Target semantic evidence changed")
    if new.occluded is True or (move.action in {"tap", "swipe"} and new.enabled is False):
        raise WorkflowViolation("Target is covered or disabled")


@runtime_checkable
class Workflow(Protocol):
    id: str
    observer: ObservationProvider
    target_key: str | None

    def propose(self, observation: ScreenObservation) -> Decision: ...
    def validate_candidate(self, observation: ScreenObservation, decision: Decision) -> None: ...
    def action_executed(self, decision: Decision) -> None: ...
    def complete(self, observation: ScreenObservation) -> None: ...
    def context(self) -> dict: ...
    def result(self) -> dict: ...
