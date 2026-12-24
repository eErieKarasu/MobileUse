"""Execute validated, ordered tasks for one configured application."""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING

from app_automation.composition import application_adapter
from app_automation.config import GameConfig, TASK_GOALS
from core.paths import PROJECT_ROOT
from runtime.engine import Agent
from runtime.policy import SafetyPolicy
from runtime.runlog import RunLog
from core.settings import Settings
from tasks.skills import prepare_sequence, prepare_sequence_workflows

if TYPE_CHECKING:
    from tasks.registry import RuntimeRegistry


def run_application_tasks(
    device, model, guard_model, settings: Settings, game: GameConfig,
    game_id: str, logs_root: Path, task_id: str | None = None, *,
    dry_run: bool = False, launch: bool = False, project_root: Path = PROJECT_ROOT,
    local_workflow: bool = False, registry: RuntimeRegistry | None = None,
    autonomous_request=None, observer=None, require_fresh_workflow: bool = False,
    then_request=None, then_task_id=None, followups=(),
) -> list[dict]:
    selected = prepare_sequence(game, game_id, task_id, project_root, autonomous_request, then_request,
                                then_task_id=then_task_id, followups=followups)
    local_workflow = local_workflow or bool(followups) or then_task_id is not None or then_request is not None or any(
        skill and skill.mode == "startup" for _, skill, _ in selected)
    if local_workflow and observer is not None:
        raise ValueError("A local workflow supplies its own observation provider")
    if local_workflow and registry is None:
        from tasks.registry import default_registry
        registry = default_registry(settings.model)
    workflows = prepare_sequence_workflows(selected, project_root, registry) if local_workflow else [None] * len(selected)
    # A later task may never start. Release its prepared observer on every exit,
    # including initialization errors or an interrupt while a preceding task runs.
    with ExitStack() as control, ExitStack() as resources:
        cleanups = []
        for workflow in workflows:
            scope = resources.enter_context(ExitStack())
            provider = workflow.observer if workflow is not None else observer
            close = getattr(provider, "close", None)
            if callable(close):
                scope.callback(close)
            cleanups.append(scope)
        acquire_input = getattr(device, "acquire_input_control", None)
        if acquire_input is not None:
            control.enter_context(acquire_input())
        results = []
        serial = getattr(getattr(device, "adb", None), "serial", None)
        for index, (task, skill, request) in enumerate(selected):
            workflow = workflows[index]
            if require_fresh_workflow:
                if workflow is None or not hasattr(workflow, 'bind_runtime'):
                    raise ValueError('Fresh-run verification requires a durable local workflow')
                workflow.require_fresh_runtime = True
            configure_storage = getattr(workflow, "configure_storage", None)
            if configure_storage is not None:
                # State belongs to the device, not to an individual run directory.
                configure_storage(logs_root, serial or "default")
            if skill:
                print(f"自动加载技能：{skill.name} ({skill.sha256[:12]})", flush=True)
            adapter = application_adapter(game_id, request, allow_natural_stamina=task.allow_natural_stamina)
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
                          RunLog(logs_root, game_id, task.id, serial=serial),text_backend=text_backend)
            result = agent.run(goal=task.goal or TASK_GOALS[task.id], package=game.game.package,
                               task_id=task.id, extra_forbidden=settings.safety.extra_forbidden,
                               dry_run=dry_run, launch=(launch and index == 0) or bool(skill and skill.mode == "startup"),
                               skill=skill, workflow=workflow, autonomous_request=request, observer=observer)
            cleanups[index].close()
            results.append(result)
            print(f"{task.id}: {result['status']} — {result['reason']}", flush=True)
            print(f"日志：{result['log_dir']}", flush=True)
            if result["status"] != "completed":
                break
        return results
