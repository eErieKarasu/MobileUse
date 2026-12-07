from __future__ import annotations

from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


Coordinate = Annotated[int, Field(ge=0)]


class EmptyArgs(StrictModel):
    pass


class TapArgs(StrictModel):
    x: Coordinate
    y: Coordinate


class SwipeArgs(StrictModel):
    x1: Coordinate
    y1: Coordinate
    x2: Coordinate
    y2: Coordinate
    duration: Annotated[int, Field(ge=100, le=2000)]


class WaitArgs(StrictModel):
    seconds: Annotated[float, Field(gt=0, le=30)]


class Tap(StrictModel):
    action: Literal["tap"]
    args: TapArgs


class Swipe(StrictModel):
    action: Literal["swipe"]
    args: SwipeArgs


class Wait(StrictModel):
    action: Literal["wait"]
    args: WaitArgs


class Control(StrictModel):
    action: Literal["back", "finish", "stop"]
    args: EmptyArgs


Action = Tap | Swipe | Wait | Control
Risk = str  # Application-defined labels; policy decides which are permitted.


class TargetBounds(StrictModel):
    left: Coordinate
    top: Coordinate
    right: Coordinate
    bottom: Coordinate


class Decision(StrictModel):
    required_target_actions: ClassVar[frozenset[str]] = frozenset({"tap", "finish"})
    # Nested union keeps the schema root an object for Structured Outputs.
    move: Action
    reason: Annotated[str, Field(min_length=1, max_length=1200)]
    observation: Annotated[str, Field(min_length=1, max_length=2000)]
    target: Annotated[str, Field(max_length=300)]
    target_bounds: TargetBounds | None
    confidence: Annotated[float, Field(ge=0, le=1)]
    risks: list[Risk]
    completion_evidence: Annotated[str, Field(max_length=1200)]

    @model_validator(mode="after")
    def require_complete_target(self):
        if self.move.action in self.required_target_actions and self.target_bounds is None:
            raise ValueError(f"{self.move.action} decisions require complete target_bounds")
        return self


class GuardVerdict(StrictModel):
    allow: bool
    screen_safe: bool
    target_safe: bool
    risks: list[Risk]
    resource: str
    reason: Annotated[str, Field(min_length=1, max_length=1200)]
    completion_verified: bool
    same_page: bool
    target_unchanged: bool
    background_only_change: bool
