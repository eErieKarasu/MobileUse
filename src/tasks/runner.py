"""Shared entry point for CLI and dashboard task execution."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from core.paths import PROJECT_ROOT
from core.settings import Settings

if TYPE_CHECKING:
    from app_automation.config import GameConfig
    from phone_agent.loop import PhoneChat
    from tasks.registry import RuntimeRegistry


def run_tasks(device, model, guard_model, settings: Settings, game: GameConfig | None = None,
              game_id: str | None = None, logs_root: Path | None = None, task_id: str | None = None,
              dry_run: bool = False, launch: bool = False,
              project_root: Path = PROJECT_ROOT, local_workflow: bool = False,
              registry: RuntimeRegistry | None = None, autonomous_request=None, observer=None,
              require_fresh_workflow: bool = False, then_request=None, then_task_id=None, followups=(),
              *, phone_chat: PhoneChat | None = None, projection: dict | None = None) -> list[dict]:
    if projection is not None:
        from tasks.projection import analyze_projection
        if (not game_id or any(value is not None for value in (
                device, model, guard_model, game, phone_chat, logs_root, autonomous_request,
                registry, observer, then_request, then_task_id))
                or followups or dry_run or launch or local_workflow or require_fresh_workflow):
            raise ValueError("Projection analysis accepts only a read-only observation")
        return analyze_projection(game_id, task_id, projection, project_root)
    if phone_chat is not None:
        from phone_agent.loop import run_phone_turn
        if (any(value is not None for value in (game, game_id, task_id, autonomous_request, registry,
                                                observer, then_request, then_task_id))
                or followups or dry_run or launch or local_workflow or require_fresh_workflow):
            raise ValueError("Phone conversation cannot be combined with game task options")
        return [run_phone_turn(device, model, guard_model, settings, phone_chat)]
    if game is None or not game_id or logs_root is None:
        raise ValueError("Game execution requires a configured game, game ID, and logs directory")
    from app_automation.runner import run_application_tasks
    return run_application_tasks(
        device, model, guard_model, settings, game, game_id, logs_root, task_id,
        dry_run=dry_run, launch=launch, project_root=project_root, local_workflow=local_workflow,
        registry=registry, autonomous_request=autonomous_request, observer=observer,
        require_fresh_workflow=require_fresh_workflow, then_request=then_request,
        then_task_id=then_task_id, followups=followups,
    )
