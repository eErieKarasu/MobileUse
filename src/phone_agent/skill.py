"""Pluggable Skill and SkillContext contracts for phone_agent."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from perception.screenshot import Screenshot
from phone_agent.events import EventBus, TargetMarkedEvent
from phone_agent.screen_state import ScreenState
from phone_agent.steps import TurnSteps, dispatch_input


SkillStatus = Literal["success", "stopped"]


@dataclass(frozen=True)
class SkillResult:
    status: SkillStatus
    reason: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class SkillContext:
    """Restricted capability & budget facade exposed to pluggable skills."""

    device: Any
    model: Any
    guard: Any
    limits: Any
    control: Any
    changes: Any
    events: EventBus
    steps: TurnSteps
    chat: Any
    context: dict[str, Any]
    serial: str | None
    remaining: Callable[[], float]
    capture: Callable[[], Screenshot]
    _verify_goal: Callable[..., dict | None] | None = None

    def screen_state(self, package: str | None = None) -> ScreenState:
        return ScreenState(self.device, self.remaining, package=package)

    def emit(self, event: Any) -> None:
        self.events.emit(event)

    def mark_target(self, screen: Screenshot, x: int, y: int, bounds: Any = None) -> None:
        self.events.emit(TargetMarkedEvent(screen=screen, x=x, y=y, bounds=bounds, serial=self.serial))

    def dispatch(
        self,
        send: Callable[[], Any],
        *,
        move: dict[str, Any],
        target: str,
        expected: str,
        receipt: str = "设备已接收操作。",
        validate: Callable[[], bool] | None = None,
        purpose: str | None = None,
        observation: str | None = None,
    ) -> bool:
        return dispatch_input(
            self.control,
            self.remaining,
            self.steps,
            self.context,
            send,
            move=move,
            target=target,
            expected=expected,
            receipt=receipt,
            validate=validate,
            purpose=purpose,
            observation=observation,
        )

    def verify_goal(self, check: Any, before: Screenshot | None = None, **kwargs) -> dict | None:
        if self._verify_goal is None:
            return None
        return self._verify_goal(check, before, **kwargs)


class SkillRejected(Exception):
    """No input was sent. Return the binding error to the planner."""


class Skill(Protocol):
    name: str
    description: str
    move: type
    enabled: bool

    def bind(self, args, source: str | None) -> dict: ...
    def run(self, ctx: SkillContext, **kwargs) -> SkillResult: ...
