"""Project-owned task routing and prompt/workflow bindings, shared by CLI and app entrypoints."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from app_automation.config import GameConfig, TaskConfig
from core.contracts import CapabilityGrant
from core.paths import PROJECT_ROOT
from tasks.workflow import TaskIdentity, Workflow, WorkflowBinding

if TYPE_CHECKING:
    from tasks.registry import RuntimeRegistry


@dataclass(frozen=True)
class TaskSkill:
    name: str
    source: str
    sha256: str
    instructions: str
    aliases: tuple[str, ...]
    identity: TaskIdentity
    workflow: WorkflowBinding | None = None
    mode: str = "task"
    allowed_capabilities: tuple[str, ...] = ()
    capability_limits: tuple[CapabilityGrant, ...] = ()

    def metadata(self) -> dict:
        return {"name": self.name, "source": self.source, "sha256": self.sha256,
                "binding": self.identity.model_dump(), "mode": self.mode,
                "allowed_capabilities": list(self.allowed_capabilities),
                "capability_limits": [c.model_dump() for c in self.capability_limits]}


def resolve_task_skill(project_root: Path, app_id: str, package: str, task: TaskConfig) -> TaskSkill:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", app_id):
        raise ValueError("Invalid app ID")
    if task.mode == "startup" and task.workflow is None:
        raise ValueError("Startup task requires a local workflow")
    if task.mode != "autonomous" and (task.allowed_capabilities or task.capability_limits):
        raise ValueError("Non-autonomous tasks cannot implicitly grant autonomous capabilities")
    root = project_root.resolve()
    app_dir = (root / "apps" / app_id).resolve()
    if not app_dir.is_relative_to(root):
        raise ValueError("App directory must be inside the project")
    manifest_bytes = json.dumps(task.model_dump(mode="json"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    if task.prompt is not None:
        prompt_path = (app_dir / task.prompt).resolve()
        if not prompt_path.is_relative_to(app_dir) or not prompt_path.is_file():
            raise ValueError(f"Missing or external task prompt file: {task.prompt} ({app_id}:{task.id})")
        if prompt_path.stat().st_size > 64_000:
            raise ValueError("Task prompt file is too large")
        document = prompt_path.read_bytes()
        try:
            body = document.decode("utf-8").strip()
        except UnicodeError as exc:
            raise ValueError(f"Invalid task prompt document: {app_id}:{task.id}") from exc
        if not body:
            raise ValueError("Task prompt instructions cannot be empty")
        source = str(prompt_path.relative_to(root))
        digest = hashlib.sha256(manifest_bytes + b"\0" + document).hexdigest()
    else:
        if package != "desktop:projection" and task.workflow is None:
            raise ValueError("Configured tasks require a bound prompt or local workflow; no unconfigured fallback")
        body = ""
        source = f"apps/{app_id}/app.yaml"
        digest = hashlib.sha256(manifest_bytes).hexdigest()
    return TaskSkill(
        f"{app_id}:{task.id}",
        source,
        digest,
        body,
        tuple(task.aliases),
        TaskIdentity(game_id=app_id, package=package, task_id=task.id),
        task.workflow,
        task.mode,
        tuple(task.allowed_capabilities),
        tuple(task.capability_limits),
    )


def prepare_workflow_factories(prepared: list[tuple[TaskConfig, TaskSkill | None]], project_root: Path,
                               registry: RuntimeRegistry | None = None) -> list[Callable[[], Workflow]]:
    from tasks.registry import default_registry
    registry = registry if registry is not None else default_registry()
    factories = []
    for task, skill in prepared:
        if not skill or not skill.workflow:
            raise ValueError("Selected task has no bound local workflow: " + task.id)
        factories.append(registry.bind(skill.identity, skill.workflow, project_root))
    return factories


def prepare_workflows(prepared: list[tuple[TaskConfig, TaskSkill | None]], project_root: Path,
                      registry: RuntimeRegistry | None = None, *, autonomous_request=None) -> list[Workflow]:
    return prepare_sequence_workflows([(task, skill, autonomous_request) for task, skill in prepared],
                                      project_root, registry)


def prepare_sequence_workflows(jobs, project_root, registry=None):
    """Build all explicitly requested workflows before touching a device/log.

    Missing dependencies/resources raise; there is no remote/unconfigured fallback.
    """
    from tasks.graph import GraphWorkflow
    workflows = []
    try:
        prepared = [(task, skill) for task, skill, _ in jobs]
        for factory, (_, _, autonomous_request) in zip(prepare_workflow_factories(prepared, project_root, registry), jobs):
            workflow = factory()
            workflows.append(workflow)
            if isinstance(workflow, GraphWorkflow):
                workflow = workflow.for_request(autonomous_request)
                workflows[-1] = workflow
            if autonomous_request is not None and not isinstance(workflow, GraphWorkflow):
                raise ValueError("Hybrid goal requires a bound graph workflow")
            if isinstance(workflow, GraphWorkflow):
                workflow.validate_request(autonomous_request)
    except BaseException:
        for workflow in workflows:
            close = getattr(workflow.observer, "close", None)
            if callable(close):
                close()
        raise
    return workflows


def prepare_tasks(game: GameConfig, game_id: str, task_id: str | None = None,
                  project_root: Path = PROJECT_ROOT, *, autonomous_request=None) -> list[tuple[TaskConfig, TaskSkill | None]]:
    """Resolve enabled task IDs or configured request aliases before any input."""
    if autonomous_request is not None:
        request = type(autonomous_request).model_validate_json(autonomous_request.model_dump_json())
        if task_id is not None or game.autonomous is None:
            raise ValueError("Explicit autonomous entry is missing or conflicts with a configured task selection")
        task = game.autonomous
        skill = resolve_task_skill(project_root, game_id, game.game.package, task)
        if skill.mode != "autonomous":
            raise ValueError("Autonomous entry requires an autonomous task configuration")
        contract = request.to_contract()
        limits = {c.capability: c.maximum for c in skill.capability_limits}
        if len(limits) != len(skill.capability_limits):
            raise ValueError("Duplicate capability limit")
        if any(c.capability not in skill.allowed_capabilities or c.maximum > limits.get(c.capability, 0)
               for c in contract.capabilities):
            raise ValueError("Requested capability or budget exceeds the bound app configuration")
        return [(task.model_copy(update={"goal": request.goal}), skill)]
    configured = [task for task in game.tasks if task_id is not None or not task.explicit_only]
    if not configured:
        raise ValueError("No configured tasks selected; use an explicit autonomous goal")
    prepared = [(task, resolve_task_skill(project_root, game_id, game.game.package, task))
                for task in configured]
    if task_id is None:
        return prepared
    request = task_id.strip()
    selected = [(task, skill) for task, skill in prepared
                if request == task.id or (skill and request in skill.aliases)]
    if len(selected) != 1:
        raise ValueError("Task request must match exactly one enabled task ID or alias")
    return selected


def prepare_sequence(game, game_id, task_id, project_root, autonomous_request=None, then_request=None,
                     *, then_task_id=None, followups=()):
    """Resolve every contract before launch. Each followup is a (task ID, request) pair with one value set."""
    selections = [(task_id, autonomous_request), *followups]
    if then_task_id is not None:
        selections.append((then_task_id, None))
    if then_request is not None:
        selections.append((None, then_request))
    if len(selections) > 1 and (None, None) in selections:
        raise ValueError("A task sequence requires an explicit selection for each step")
    jobs = []
    for selector, request in selections:
        selected = prepare_tasks(game, game_id, selector, project_root, autonomous_request=request)
        jobs.extend((task, skill, request) for task, skill in selected)
    if len(selections) == 1:
        return jobs
    if len({task.id for task, _, _ in jobs}) != len(jobs):
        raise ValueError("Each task may only appear once in a sequence")
    for _, skill, request in jobs:
        if not skill or not skill.workflow:
            raise ValueError("Each task in a sequence requires a bound workflow")
        if request is None and skill.mode not in {"startup", "task"}:
            raise ValueError("An autonomous task requires an explicit goal")
        if request is not None:
            goals = skill.workflow.parameters.get("batch_goals", ())
            if request.goal.strip() not in goals or not getattr(request, "allow_free_gacha", False):
                raise ValueError("A goal in a sequence requires a bound batch goal and explicit free draw permission")
    return jobs
