"""Explicit trusted-code registration. Config files never name Python imports."""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from perception.observation import ObservationProvider
from tasks.workflow import ObserverBinding, TaskIdentity, Workflow, WorkflowBinding


ObserverFactory = Callable[[ObserverBinding, Path], ObservationProvider]
WorkflowFactory = Callable[[ObservationProvider, dict], Workflow]


@dataclass(frozen=True)
class WorkflowRegistration:
    bindings: frozenset[tuple[str, str, str]]
    factory: WorkflowFactory


class RuntimeRegistry:
    def __init__(self, *, workflows_for=None):
        self._observers: dict[str, ObserverFactory] = {}
        self._workflows: dict[str, WorkflowRegistration] = {}
        self._workflows_for = workflows_for
        self._loaded_apps: set[str] = set()
        self._lock = Lock()

    def register_observer(self, name: str, factory: ObserverFactory) -> None:
        with self._lock:
            if name in self._observers:
                raise ValueError("Duplicate observer registration: " + name)
            self._observers[name] = factory

    def register_workflow(self, name: str, bindings: set[tuple[str, str, str]], factory: WorkflowFactory) -> None:
        with self._lock:
            if name in self._workflows or not bindings:
                raise ValueError("Duplicate or unbound workflow registration: " + name)
            self._workflows[name] = WorkflowRegistration(frozenset(bindings), factory)

    def _load_app(self, game_id):
        if self._workflows_for is None:
            return
        with self._lock:
            if game_id in self._loaded_apps:
                return
            register = self._workflows_for(game_id)
            if register is None:
                return
            # A failed or conflicting app registration must leave the existing registry intact.
            staging = RuntimeRegistry()
            staging._observers = self._observers.copy()
            staging._workflows = self._workflows.copy()
            register(staging)
            self._observers, self._workflows = staging._observers, staging._workflows
            self._loaded_apps.add(game_id)

    def bind(self, identity: TaskIdentity, binding: WorkflowBinding, project_root: Path) -> Callable[[], Workflow]:
        # Capture validated copies, so caller mutations cannot switch factories.
        identity = TaskIdentity.model_validate_json(identity.model_dump_json())
        binding = WorkflowBinding.model_validate_json(binding.model_dump_json())
        self._load_app(identity.game_id)
        entry = self._workflows.get(binding.id)
        if entry is None:
            raise ValueError("Unregistered workflow: " + binding.id)
        if identity.key() not in entry.bindings:
            raise ValueError("Workflow registration does not match the game, package and task")
        observer_factory = self._observers.get(binding.perception.id)
        if observer_factory is None:
            raise ValueError("Unregistered observation provider: " + binding.perception.id)
        if binding.perception.resource is not None:
            from perception.resources import resource_file
            resource_file(project_root, binding.perception.resource)

        def create() -> Workflow:
            observer_config = ObserverBinding.model_validate_json(binding.perception.model_dump_json())
            observer = observer_factory(observer_config, project_root)
            if (not isinstance(observer, ObservationProvider) or not isinstance(observer.id, str) or
                    not observer.id or not isinstance(observer.fingerprint, str) or not observer.fingerprint):
                raise ValueError("Registered observer does not implement its contract")
            workflow = entry.factory(observer, deepcopy(binding.parameters))
            if (not isinstance(workflow, Workflow) or workflow.id != binding.id or
                    workflow.observer is not observer):
                raise ValueError("Registered workflow does not implement its bound contract")
            return workflow

        return create


def default_registry(vision_model=None, *, model_factory=None) -> RuntimeRegistry:
    from app_automation.composition import runtime_registry
    return runtime_registry(vision_model, model_factory=model_factory)
