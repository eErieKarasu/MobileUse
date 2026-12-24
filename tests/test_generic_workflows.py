import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from examples.offline_preferences import (IDENTITY, PACKAGE, PreferencesWorkflow, ScriptedGuard,
                                          SnapshotObserver, SyntheticRuntime, build, registry)
from app_automation.config import GameConfig, load_game
from perception.changes import ChangeAnalyzer
from perception.observation import ScreenObservation
from perception.replay import evaluate
from core.settings import Limits, Settings
from tasks.registry import RuntimeRegistry
from tasks.runner import run_tasks
from tasks.skills import prepare_tasks, prepare_workflow_factories
from tasks.workflow import ObserverBinding


@pytest.fixture
def app(tmp_path):
    root = tmp_path / "another application"
    dataset = build(root)
    return root, dataset


def run_example(root, *, runtime=None, guard=None, registered=None, **kwargs):
    runtime, guard = runtime or SyntheticRuntime(root), guard or ScriptedGuard()
    settings = Settings(limits=Limits(settle_seconds=0, max_replans=0))
    result = run_tasks(runtime, guard, guard, settings, load_game(root / "apps", IDENTITY[0]), IDENTITY[0],
                       root / "runtime-logs", task_id="应用演示设置", project_root=root,
                       local_workflow=True, registry=registered or registry(), **kwargs)[0]
    return result, runtime, guard


@pytest.mark.parametrize("size", [(720, 400), (400, 600)])
def test_another_app_task_and_ui_tree_provider_reuse_the_same_runner(tmp_path, size):
    root = tmp_path / "independent app"
    dataset = build(root, size=size)
    result, runtime, guard = run_example(root)
    assert result["status"] == "completed" and result["workflow"]["completion_outcome"] == "applied"
    assert len(runtime.actions) == 1 and guard.calls == result["api_calls"] == 2
    assert result["skill"]["binding"] == {"game_id": IDENTITY[0], "package": PACKAGE, "task_id": IDENTITY[2]}
    assert result["change_analysis"]["mode"] == "shadow"
    assert result["change_analysis"]["reports"] == 5 and not result["change_analysis"]["errors"]
    events = [json.loads(s) for s in (Path(result["log_dir"]) / "actions.jsonl").read_text().splitlines()]
    observations = [e["observation"] for e in events if e["event"] == "workflow_observation"]
    assert observations[0]["scene_id"] == "preferences.panel"
    assert observations[0]["elements"][0]["evidence"][0]["source"] == "ui_tree"
    assert observations[0]["frame"]["width"] == size[0]
    prepared = prepare_tasks(load_game(root / "apps", IDENTITY[0]), IDENTITY[0], "apply_setting", root)
    report = evaluate(dataset, prepare_workflow_factories(prepared, root, registry())[0])
    assert report["summary"]["samples_correct"] == 4
    assert report["summary"]["sequences_correct"] == 3
    assert report["summary"]["changes_correct"] == 2
    assert not report["unattended_device_verified"]


@pytest.mark.parametrize("state", ["overlay", "unknown"])
def test_known_base_scene_with_overlay_and_unknown_scene_both_stop(app, state):
    root, _ = app
    result, runtime, guard = run_example(root, runtime=SyntheticRuntime(root, [state]))
    assert result["status"] == "stopped" and not runtime.actions and guard.calls == 0


def test_generic_cli_replay_resolves_game_task_and_provider_from_registration(app, capsys):
    from cli.replay import run
    root, dataset = app
    args = argparse.Namespace(game=IDENTITY[0], task="应用演示设置", dataset=dataset, output_dir=root / "reports")
    assert run(args, root, registry()) == 0
    assert "Report:" in capsys.readouterr().out


@pytest.mark.parametrize("allow", [True, False])
def test_shadow_analysis_errors_never_replace_guard_decisions(app, monkeypatch, allow):
    root, _ = app

    def fail(*args, **kwargs):
        raise ValueError("Synthetic diagnostic failure")

    monkeypatch.setattr(ChangeAnalyzer, "analyze", fail)
    guard = ScriptedGuard(allow=allow, risks=[] if allow else ["purchase"])
    result, runtime, guard = run_example(root, guard=guard)
    assert result["status"] == ("completed" if allow else "stopped")
    assert len(runtime.actions) == (1 if allow else 0)
    assert result["change_analysis"]["errors"] > 0
    assert guard.calls == (2 if allow else 1)


def test_stale_observation_stops_before_independent_guard_or_input(app):
    root, _ = app

    class StaleObserver(SnapshotObserver):
        def observe(self, screen):
            if not hasattr(self, "first"):
                self.first = super().observe(screen)
            return self.first

    registered = RuntimeRegistry()
    registered.register_observer("example-ui-snapshots-v1", StaleObserver)
    registered.register_workflow("example-apply-setting-v1", {IDENTITY}, PreferencesWorkflow)
    result, runtime, guard = run_example(root, registered=registered)
    assert result["status"] == "stopped" and "exact current frame" in result["reason"]
    assert not runtime.actions and guard.calls == 0


@pytest.mark.parametrize("field,value", [("enabled", False), ("text", "Buy"), ("attributes", {"cost": "premium"})])
def test_semantic_state_blocks_input_even_if_pixels_and_guard_are_unchanged(app, field, value):
    root, _ = app

    class ChangingObserver(SnapshotObserver):
        calls = 0

        def observe(self, screen):
            observation = super().observe(screen)
            self.calls += 1
            if self.calls > 1:
                element = observation.elements[0].model_copy(update={field: value})
                observation = observation.model_copy(update={"elements": [element]})
            return observation

    registered = RuntimeRegistry()
    registered.register_observer("example-ui-snapshots-v1", ChangingObserver)
    registered.register_workflow("example-apply-setting-v1", {IDENTITY}, PreferencesWorkflow)
    result, runtime, guard = run_example(root, registered=registered)
    assert result["status"] == "stopped" and not runtime.actions and guard.calls == 1
    assert result["change_analysis"]["events"]["element_properties_changed"] == 1


@pytest.mark.parametrize("fault", ["workflow", "provider", "binding", "external-resource"])
def test_unregistered_or_mismatched_adapters_fail_before_device_use(app, fault):
    root, _ = app
    binding_file = root / "apps/preferences/app.yaml"
    binding = json.loads(binding_file.read_text())
    task = binding["tasks"][0]
    registered = registry()
    if fault == "workflow":
        task["workflow"]["id"] = "unregistered-workflow-v1"
    elif fault == "provider":
        task["workflow"]["perception"]["id"] = "unregistered-provider-v1"
    elif fault == "external-resource":
        task["workflow"]["perception"]["resource"] = "../outside.json"
    else:
        registered = RuntimeRegistry()
        registered.register_observer("example-ui-snapshots-v1", SnapshotObserver)
        registered.register_workflow("example-apply-setting-v1", {("other", PACKAGE, IDENTITY[2])}, PreferencesWorkflow)
    binding_file.write_text(json.dumps(binding))
    with pytest.raises(ValueError):
        run_tasks(object(), object(), object(), Settings(), load_game(root / "apps", IDENTITY[0]),
                  IDENTITY[0], root / "never-created", project_root=root, local_workflow=True, registry=registered)
    assert not (root / "never-created").exists()


def test_new_task_ids_require_explicit_skill_and_goal():
    for task in ({"id": "new_task", "goal": "Do something"}, {"id": "new_task", "prompt": "prompts/some.md"}):
        with pytest.raises(ValueError, match="bound prompt/workflow and explicit goal"):
            GameConfig.model_validate({"game": {"name": "test", "package": PACKAGE}, "tasks": [task]})


def test_default_registry_loads_only_the_bound_app_and_preserves_custom_registries(app, monkeypatch):
    from app_automation import composition
    from tasks.registry import default_registry
    root, _ = app
    prepared = prepare_tasks(load_game(root / "apps", IDENTITY[0]), IDENTITY[0], "apply_setting", root)
    selected = []

    def register(runtime):
        runtime.register_observer("example-ui-snapshots-v1", SnapshotObserver)
        runtime.register_workflow("example-apply-setting-v1", {IDENTITY}, PreferencesWorkflow)

    def choose(game_id):
        selected.append(game_id)
        return SimpleNamespace(register_workflows=register)

    monkeypatch.setattr(composition, "registered_app", choose)
    registry = default_registry()
    with pytest.raises(ValueError, match="Unregistered workflow"):
        prepare_workflow_factories(prepared, root, RuntimeRegistry())
    assert selected == []
    for _ in range(2):
        prepare_workflow_factories(prepared, root, registry)
    assert selected == [IDENTITY[0]]
    with pytest.raises(ValueError, match="Duplicate observer"):
        registry.register_observer("example-ui-snapshots-v1", SnapshotObserver)


def test_bounded_observer_receives_task_deadline_and_is_closed_after_guard_rejection(app):
    root, _ = app
    seen, closed = [], []

    class Bounded(SnapshotObserver):
        def observe_with_timeout(self, screen, timeout):
            seen.append(timeout)
            return super().observe(screen)

        def stats(self): return {"calls": len(seen)}
        def close(self): closed.append(True)

    registered = RuntimeRegistry()
    registered.register_observer("example-ui-snapshots-v1", Bounded)
    registered.register_workflow("example-apply-setting-v1", {IDENTITY}, PreferencesWorkflow)
    result, runtime, guard = run_example(root, registered=registered,
        guard=ScriptedGuard(allow=False, risks=["purchase"]))
    assert seen and all(0 < t <= 600 for t in seen)
    assert not runtime.actions and guard.calls == 1
    assert result["observation_model"]["calls"] == len(seen)
    assert closed == [True]


def test_bound_factory_snapshots_config_and_isolates_each_instance(app):
    root, _ = app
    prepared = prepare_tasks(load_game(root / "apps", IDENTITY[0]), IDENTITY[0], "apply_setting", root)
    skill = prepared[0][1]
    skill.workflow.parameters["items"] = ["original"]
    skill.workflow.perception.parameters["items"] = ["original"]
    seen = []

    def observer_factory(config, project_root):
        seen.append(list(config.parameters["items"]))
        config.parameters["items"].append("observer-mutated")
        return SnapshotObserver(ObserverBinding(id=config.id, resource=config.resource), project_root)

    def workflow_factory(observer, parameters):
        seen.append(list(parameters["items"]))
        parameters["items"].append("workflow-mutated")
        return PreferencesWorkflow(observer, {})

    registered = RuntimeRegistry()
    registered.register_observer("example-ui-snapshots-v1", observer_factory)
    registered.register_workflow("example-apply-setting-v1", {IDENTITY}, workflow_factory)
    factory = prepare_workflow_factories(prepared, root, registered)[0]
    skill.workflow.parameters["items"].append("caller-mutated")
    skill.workflow.perception.resource = "../not-the-bound-resource"
    a, b = factory(), factory()
    assert a is not b and a.observer is not b.observer
    assert seen == [["original"]] * 4
