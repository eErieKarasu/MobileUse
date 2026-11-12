from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from runtime.engine import Agent
from runtime.runlog import RunLog
from games.base import GameConfig, TASK_GOALS
from runtime.policy import SafetyPolicy
from composition import application_adapter
from settings import Settings
from tasks.skills import PROJECT_ROOT, prepare_tasks, prepare_workflows

if TYPE_CHECKING:
    from tasks.registry import RuntimeRegistry


def run_tasks(device, model, guard_model, settings: Settings, game: GameConfig,
              game_id: str, logs_root: Path, task_id: str | None = None,
              dry_run: bool = False, launch: bool = False,
              project_root: Path = PROJECT_ROOT, local_workflow: bool = False,
              registry: RuntimeRegistry | None = None, autonomous_request=None, observer=None) -> list[dict]:
    if local_workflow and observer is not None:
        raise ValueError("A local workflow supplies its own observation provider")
    selected = prepare_tasks(game, game_id, task_id, project_root, autonomous_request=autonomous_request)
    if local_workflow and registry is None:
        from tasks.registry import default_registry
        registry = default_registry(settings.model)
    workflows = prepare_workflows(selected, project_root, registry, autonomous_request=autonomous_request
                                  ) if local_workflow else [None] * len(selected)
    results = []
    for index, (task, skill) in enumerate(selected):
        workflow = workflows[index]
        if skill:
            print(f"自动加载技能：{skill.name} ({skill.sha256[:12]})", flush=True)
        adapter = application_adapter(game_id, autonomous_request, allow_natural_stamina=task.allow_natural_stamina)
        text_backend = None
        if settings.targeting.ocr_worker:
            if workflow is not None:
                text_backend = getattr(workflow.observer, "text_backend", None)
            if text_backend is None:
                from perception.text import MacVisionTextBackend
                worker = Path(settings.targeting.ocr_worker)
                text_backend = MacVisionTextBackend(worker if worker.is_absolute() else project_root / worker)
        agent = Agent(device, model, guard_model, settings.limits,
                      SafetyPolicy(settings.safety.min_confidence, game.blocked_regions,
                                   adapter=adapter),
                      RunLog(logs_root, game_id, task.id),text_backend=text_backend)
        try:
            result = agent.run(goal=task.goal or TASK_GOALS[task.id], package=game.game.package,
                               task_id=task.id, extra_forbidden=settings.safety.extra_forbidden,
                               dry_run=dry_run, launch=launch and index == 0, skill=skill,
                               workflow=workflow, autonomous_request=autonomous_request, observer=observer)
        finally:
            provider = workflow.observer if workflow is not None else observer
            if provider is not None and callable(getattr(provider, "close", None)):
                provider.close()
        results.append(result)
        print(f"{task.id}: {result['status']} — {result['reason']}", flush=True)
        print(f"日志：{result['log_dir']}", flush=True)
        if result["status"] != "completed":
            break
    return results
