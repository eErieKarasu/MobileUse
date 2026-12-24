"""Structured semantic event bus and side-channel trace recording for phone turns."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
from typing import Any

from phone_agent.search_diagnostics import _owner_only, save_review_frames


@dataclass(frozen=True)
class StepEvent:
    step: dict[str, Any]
    kind: str = "step"


@dataclass(frozen=True)
class TargetMarkedEvent:
    screen: Any
    x: int
    y: int
    bounds: Any = None
    serial: str | None = None
    kind: str = "target_marked"


@dataclass(frozen=True)
class GeometryEvent:
    measurements: dict[str, Any]
    screen: Any = None
    model_input: Any = None
    crop_offset: tuple[int, int] = (0, 0)
    crop_size: Any = None
    display_rotation: int | None = None
    review_screen: Any = None
    kind: str = "geometry"


@dataclass(frozen=True)
class ReadbackEvent:
    record: dict[str, Any]
    kind: str = "readback"


@dataclass(frozen=True)
class ActionDispatchedEvent:
    action: dict[str, Any]
    kind: str = "action_dispatched"


@dataclass(frozen=True)
class GoalVerifiedEvent:
    evidence: str
    dispatched: bool = True
    identity: dict[str, Any] = field(default_factory=dict)
    kind: str = "goal_verified"


class EventBus:
    """Synchronous in-process pub-sub bus for structured phone-agent events."""

    def __init__(self):
        self._handlers: dict[type | None, list[Callable[[Any], None]]] = {}

    def subscribe(self, handler: Callable[[Any], None], event_type: type | None = None) -> Callable[[], None]:
        bucket = self._handlers.setdefault(event_type, [])
        bucket.append(handler)

        def unsubscribe():
            if handler in bucket:
                bucket.remove(handler)

        return unsubscribe

    def emit(self, event: Any) -> None:
        for key in (type(event), None):
            for handler in list(self._handlers.get(key, ())):
                handler(event)


def write_search_log(root: Path, fields: dict[str, Any], *, readback: bool = False, now: datetime | None = None) -> bool:
    """Append one search diagnostic or readback record to its daily JSONL file."""
    now = now or datetime.now().astimezone()
    directory = root / "phone-search"
    if readback:
        directory = directory / "readback"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(directory / f"{now.date()}.jsonl", "a", encoding="utf-8", opener=_owner_only) as out:
            out.write(json.dumps({"timestamp": now.isoformat(), **fields}, ensure_ascii=False) + "\n")
        return True
    except (OSError, ValueError):
        return False


class TraceRecorder:
    """Side-channel subscriber for UI step updates, target markers, and search diagnostics."""

    def __init__(
        self,
        *,
        on_step: Callable[[dict], None] | None = None,
        on_target: Callable | None = None,
        on_search_geometry: Callable[[dict], None] | None = None,
        on_search_readback: Callable[[dict], bool | None] | None = None,
        on_search_review_frame: Callable[..., dict] | None = None,
        logs_root: Path | None = None,
        on_archive_failed: Callable[[], None] | None = None,
        on_readback_failed: Callable[[], None] | None = None,
    ):
        self.on_step = on_step
        self.on_target = on_target
        self.logs_root = logs_root
        self.on_search_geometry = on_search_geometry or (self._default_geometry if logs_root is not None else None)
        self.on_search_readback = on_search_readback or (self._default_readback if logs_root is not None else None)
        self.on_search_review_frame = on_search_review_frame or (
            (lambda m, **kw: save_review_frames(logs_root, m, **kw)) if logs_root is not None else None
        )
        self.on_archive_failed = on_archive_failed
        self.on_readback_failed = on_readback_failed
        self.last_logged_geometry: dict[str, Any] | None = None

    def _default_geometry(self, measurements: dict[str, Any]) -> None:
        if self.logs_root is not None and write_search_log(self.logs_root, measurements):
            self.last_logged_geometry = measurements

    def _default_readback(self, record: dict[str, Any]) -> bool:
        return write_search_log(self.logs_root, record, readback=True)

    def attach(self, bus: EventBus) -> list[Callable[[], None]]:
        return [
            bus.subscribe(self.handle_step, StepEvent),
            bus.subscribe(self.handle_target, TargetMarkedEvent),
            bus.subscribe(self.handle_geometry, GeometryEvent),
            bus.subscribe(self.handle_readback, ReadbackEvent),
        ]

    def handle_step(self, event: StepEvent) -> None:
        if self.on_step is not None:
            self.on_step(event.step)

    def handle_target(self, event: TargetMarkedEvent) -> None:
        if self.on_target is not None:
            self.on_target(event.screen, event.x, event.y, event.bounds, serial=event.serial)

    def handle_geometry(self, event: GeometryEvent) -> None:
        measurements = event.measurements
        capture = measurements.get("stage") in {"PRE_PASTE_VERIFICATION", "SEARCH_ENTRY"} or measurements.get("failure_reason")
        if (
            capture
            and self.on_search_review_frame is not None
            and event.screen is not None
            and (event.model_input is not None or measurements.get("source") == "local_ocr")
        ):
            kwargs = dict(
                screen=event.screen,
                model_input=event.model_input,
                crop_offset=event.crop_offset,
                crop_size=event.crop_size,
                display_rotation=event.display_rotation,
            )
            if event.review_screen is not None:
                kwargs["review_screen"] = event.review_screen
            archive = self.on_search_review_frame(measurements, **kwargs)
            measurements.update(archive)
            if archive.get("frame_archive_status") == "write_failed" and self.on_archive_failed is not None:
                self.on_archive_failed()
        if self.on_search_geometry is not None:
            self.on_search_geometry(measurements)
            if self.logs_root is None:
                self.last_logged_geometry = measurements

    def handle_readback(self, event: ReadbackEvent) -> None:
        if self.on_search_readback is not None:
            written = self.on_search_readback(event.record)
            if written is False and self.on_readback_failed is not None:
                self.on_readback_failed()
