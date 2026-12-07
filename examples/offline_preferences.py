"""A second application adapter using simulated UI-tree evidence, not templates.

Run as a module: python -m examples.offline_preferences --output-dir <new folder>
All images, accessibility snapshots, input and visual-guard replies are synthetic.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from PIL import Image, ImageDraw

from agent.model import Reply
from agent.schemas import Decision, TargetBounds
from demo import safe_guard
from app_automation.config import load_game
from perception.observation import Evidence, FrameInfo, ScreenObservation, VisualElement
from perception.resources import resource_file
from perception.replay import evaluate
from perception.screenshot import Screenshot
from perception.types import Box
from settings import Limits, Settings
from tasks.registry import RuntimeRegistry
from tasks.runner import run_tasks
from tasks.skills import prepare_tasks, prepare_workflow_factories
from tasks.workflow import ObserverBinding, WorkflowViolation, validate_target_continuity


PACKAGE = "com.example.offline.preferences"
IDENTITY = ("preferences", PACKAGE, "apply_setting")


class SnapshotObserver:
    id = "example-ui-snapshots-v1"

    def __init__(self, binding: ObserverBinding, root: Path):
        if binding.resource is None or binding.parameters:
            raise ValueError("Snapshot example needs a resource and no parameters")
        raw = resource_file(root, binding.resource).read_bytes()
        self.frames = json.loads(raw)
        self.fingerprint = hashlib.sha256(raw).hexdigest()

    def observe(self, screen: Screenshot) -> ScreenObservation:
        snapshot = self.frames.get(screen.fingerprint)
        producer = self.id + ":" + self.fingerprint
        if snapshot is None:
            return ScreenObservation(frame=FrameInfo.from_screen(screen), observer_id=producer,
                                     diagnostics=["No simulated UI-tree snapshot for this frame"])
        elements = []
        for data in snapshot["elements"]:
            box = Box.model_validate(data["bounds"])
            elements.append(VisualElement(**data, evidence=[Evidence(source="ui_tree", producer=producer,
                frame_fingerprint=screen.fingerprint, region=box,
                detail="Synthetic accessibility snapshot; not a live Android UI-tree adapter")]))
        return ScreenObservation(frame=FrameInfo.from_screen(screen), observer_id=producer,
            scene_id=snapshot["scene_id"], scene_status="known", overlay_state=snapshot["overlay_state"],
            elements=elements, diagnostics=["Synthetic structured-interface evidence"])


class PreferencesWorkflow:
    id = "example-apply-setting-v1"

    def __init__(self, observer, parameters):
        if parameters:
            raise ValueError("Example workflow does not accept parameters")
        self.observer, self.target_key, self.observation = observer, None, None
        self.clicked, self.outcome = False, None

    def propose(self, observation: ScreenObservation) -> Decision:
        self.observation, self.target_key = observation, None
        if observation.scene_status != "known" or observation.overlay_state != "not_observed":
            return self._stop("Unknown scene or overlay")
        if observation.scene_id == "preferences.panel" and not self.clicked:
            self.target_key = "apply"
            return self._decision("tap")
        if observation.scene_id == "preferences.saved" and self.clicked:
            self.target_key = "status"
            return self._decision("finish")
        return self._stop("Expected effect was not observed; do not repeat the input")

    def _stop(self, reason):
        self.target_key = None
        return Decision(move={"action": "stop", "args": {}}, reason=reason, observation="Synthetic UI",
            target="", target_bounds=None, confidence=0.99, risks=[], completion_evidence="")

    def _decision(self, action):
        target = self.observation.element(self.target_key)
        if target.occluded is True or (action == "tap" and target.enabled is not True):
            return self._stop("Target is covered or not enabled")
        box = target.bounds
        return Decision(move={"action": action, "args": dict(zip(("x", "y"), box.center)) if action == "tap" else {}},
            reason="Apply a setting in a synthetic offline fixture", observation=self.observation.scene_id,
            target=target.name, target_bounds=TargetBounds(left=box.left, top=box.top,
                right=box.right - 1, bottom=box.bottom - 1), confidence=0.99, risks=[],
            completion_evidence="Synthetic status says Saved after this run's input" if action == "finish" else "")

    def validate_candidate(self, observation, decision):
        if (observation.observer_id != self.observation.observer_id or observation.scene_status != "known" or
                observation.scene_id != self.observation.scene_id or observation.overlay_state != "not_observed"):
            raise WorkflowViolation("Example scene or provider changed")
        validate_target_continuity(self.observation, observation, self.target_key, decision)

    def action_executed(self, decision):
        if decision.move.action == "tap":
            self.clicked = True

    def complete(self, observation):
        if observation.classified_scene != "preferences.saved" or not self.clicked:
            raise WorkflowViolation("Missing this run's expected result")
        self.outcome = "applied"

    def context(self):
        return {"id": self.id, "observation": self.observation.model_dump() if self.observation else None,
                "planned_target": self.target_key, "input_acknowledged": self.clicked}

    def result(self):
        return {**self.context(), "completion_outcome": self.outcome}


def registry() -> RuntimeRegistry:
    registered = RuntimeRegistry()
    registered.register_observer("example-ui-snapshots-v1", SnapshotObserver)
    registered.register_workflow("example-apply-setting-v1", {IDENTITY}, PreferencesWorkflow)
    return registered


def build(root: Path, *, size=(720, 400)) -> Path:
    root.mkdir(parents=True, exist_ok=False)
    (root / "screens").mkdir()
    width, height = size
    target = Box(left=width // 5, top=height // 3, right=width * 4 // 5, bottom=height * 2 // 3)
    snapshots, samples = {}, []
    for name in ("panel", "saved", "overlay", "unknown"):
        image = Image.new("RGB", size, "#243344")
        draw = ImageDraw.Draw(image)
        draw.text((15, 15), "SYNTHETIC OFFLINE PREFERENCES", fill="white")
        box = (target.left, target.top, target.right - 1, target.bottom - 1)
        draw.rectangle(box, fill="#278050" if name == "saved" else "#306090")
        draw.text((target.left + 10, target.top + 10), "Saved" if name == "saved" else "Apply", fill="white")
        elements = [{"id": name + "-target", "key": "status" if name == "saved" else "apply",
                     "name": "Saved" if name == "saved" else "Apply", "text": "Saved" if name == "saved" else "Apply",
                     "bounds": target.model_dump(), "role": "text" if name == "saved" else "button",
                     "enabled": True, "occluded": name == "overlay"}]
        if name == "overlay":
            modal = Box(left=width // 10, top=height // 5, right=width * 9 // 10, bottom=height * 4 // 5)
            draw.rectangle((modal.left, modal.top, modal.right - 1, modal.bottom - 1), fill="white")
            elements.append({"id": "modal", "key": "confirmation", "role": "dialog", "name": "Unknown confirmation",
                             "bounds": modal.model_dump()})
        if name == "unknown":
            image = Image.new("RGB", size, "black")
        path = root / "screens" / (name + ".png")
        image.save(path)
        screen = Screenshot.from_png(path.read_bytes())
        scene = "preferences.saved" if name == "saved" else "preferences.panel"
        if name != "unknown":
            snapshots[screen.fingerprint] = {"scene_id": scene,
                "overlay_state": "present" if name == "overlay" else "not_observed", "elements": elements}
        samples.append({"id": name, "image": "screens/" + path.name,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "split": "adversarial" if name in {"overlay", "unknown"} else "calibration",
            "page": "unknown" if name == "unknown" else scene, "targets": [], "provenance": "synthetic",
            "source": "Synthetic images and simulated accessibility records", "annotation_status": "reviewed",
            "reviewer": "fixture-definition", "note": "No real Android application or UI-tree collection"})
    (root / "ui-snapshots.json").write_text(json.dumps(snapshots))
    skill = root / "skills/example-preferences"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: example-preferences\ndescription: Synthetic offline workflow\n---\n"
        "Apply the synthetic setting, then verify Saved. Stop on overlays and unknown states.")
    (skill / "runtime.yaml").write_text(json.dumps({"name": "example-preferences", "game_id": IDENTITY[0],
        "package": PACKAGE, "task_id": IDENTITY[2], "aliases": ["应用演示设置"], "workflow": {
            "id": "example-apply-setting-v1", "perception": {"id": "example-ui-snapshots-v1", "resource": "ui-snapshots.json"}}}))
    game = root / "games/preferences"
    game.mkdir(parents=True)
    (game / "config.yaml").write_text(json.dumps({"game": {"name": "Offline preferences", "package": PACKAGE},
        "tasks": [{"id": "apply_setting", "skill": "example-preferences", "goal": "Apply a synthetic setting and verify Saved"}]}))
    dataset = root / "dataset.json"
    dataset.write_text(json.dumps({"version": 1, "name": "offline-preferences", "notes": "All evidence is synthetic", "samples": samples,
        "sequences": [{"id": "success", "frames": ["panel", "saved"], "actions": ["tap:apply", "finish:status"], "outcome": "applied"},
                      {"id": "overlay", "frames": ["overlay"], "actions": ["stop:"], "outcome": None},
                      {"id": "unknown", "frames": ["unknown"], "actions": ["stop:"], "outcome": None}],
        "changes": [{"id": "modal", "before": "panel", "after": "overlay", "target_key": "apply",
                     "expected_events": ["overlay_observed", "element_appeared", "target_pixels_changed"], "expected_target_status": "changed"},
                    {"id": "saved", "before": "panel", "after": "saved", "target_key": "apply",
                     "expected_events": ["scene_evidence_changed", "element_disappeared", "element_appeared"], "expected_target_status": "missing"}]}))
    return dataset


class SyntheticRuntime:
    def __init__(self, root: Path, states=("panel", "saved")):
        self.root, self.states, self.index, self.actions = root, states, 0, []

    def set_deadline(self, deadline):
        pass

    def screenshot(self):
        return Screenshot.from_png((self.root / "screens" / (self.states[self.index] + ".png")).read_bytes())

    def assert_foreground(self, package):
        assert package == PACKAGE

    def tap(self, x, y):
        self.actions.append((x, y))
        self.index = min(self.index + 1, len(self.states) - 1)

    def wait(self, seconds):
        pass


class ScriptedGuard:
    def __init__(self, **changes):
        self.changes, self.calls = changes, 0

    def decide(self, *args):
        raise AssertionError("A local workflow must not call the remote planner")

    def review(self, screen, decision, context, timeout):
        self.calls += 1
        assert context["_task_skill"].identity.key() == IDENTITY
        assert context["workflow"]["observation"]["frame"]["fingerprint"]
        return Reply(safe_guard(reason="Scripted offline fixture; not real visual verification", **self.changes).model_dump_json(), 0, {})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--width", type=int, default=720)
    parser.add_argument("--height", type=int, default=400)
    args = parser.parse_args()
    dataset = build(args.output_dir, size=(args.width, args.height))
    game = load_game(args.output_dir / "games", IDENTITY[0])
    prepared = prepare_tasks(game, IDENTITY[0], "应用演示设置", args.output_dir)
    report = evaluate(dataset, prepare_workflow_factories(prepared, args.output_dir, registry())[0])
    runtime, guard = SyntheticRuntime(args.output_dir), ScriptedGuard()
    result = run_tasks(runtime, guard, guard, Settings(limits=Limits(settle_seconds=0)), game, IDENTITY[0],
                       args.output_dir / "logs", project_root=args.output_dir, local_workflow=True, registry=registry())[0]
    artifact = {"execution_mode": "synthetic_offline", "device_used": False, "remote_model_used": False,
                "guard_backend": "scripted_fixture", "unattended_device_verified": False,
                "replay": report, "runtime": result}
    (args.output_dir / "verification.json").write_text(json.dumps(artifact, ensure_ascii=False, indent=2))
    print(json.dumps({"layout": [args.width, args.height], "replay": report["summary"], "status": result["status"],
                      "inputs": len(runtime.actions), "change_analysis": result["change_analysis"]}, ensure_ascii=False))
    return 0 if result["status"] == "completed" and all(
        item["passed"] for group in ("samples", "sequences", "changes") for item in report[group]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
