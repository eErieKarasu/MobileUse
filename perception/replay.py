"""Offline recognition and state-transition evaluation; never loads a device/model."""
from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, model_validator

from perception.resources import resource_file
from perception.changes import ChangeAnalyzer, ChangeKind
from perception.screenshot import Screenshot
from perception.types import Box, Record
from runtime.policy import SafetyPolicy
from tasks.workflow import Workflow


class ExpectedTarget(Record):
    label: str
    bounds: Box


class ReplaySample(Record):
    id: str
    image: str
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    split: Literal["calibration", "temporal", "adversarial"]
    page: Annotated[str, Field(min_length=1)]
    targets: list[ExpectedTarget]
    provenance: Literal["real", "synthetic", "synthetic_perturbation"]
    source: str
    annotation_status: Literal["reviewed"]
    reviewer: str
    note: str


class ReplaySequence(Record):
    id: str
    frames: Annotated[list[str], Field(min_length=1)]
    actions: list[str]
    outcome: str | None


class ReplayChangeCase(Record):
    id: str
    before: str
    after: str
    target_key: str | None = None
    target_bounds: Box | None = None
    expected_events: list[ChangeKind]
    expected_target_status: Literal["not_specified", "stable_evidence", "changed", "missing", "unresolved"] | None = None


class ReplayDataset(Record):
    version: Literal[1]
    name: str
    samples: Annotated[list[ReplaySample], Field(min_length=1)]
    sequences: list[ReplaySequence]
    changes: list[ReplayChangeCase] = Field(default_factory=list)
    notes: str

    @model_validator(mode="after")
    def consistent_sequences(self):
        ids = {s.id for s in self.samples}
        if len(ids) != len(self.samples) or len({s.id for s in self.sequences}) != len(self.sequences):
            raise ValueError("Duplicate replay IDs")
        for seq in self.sequences:
            if len(seq.frames) != len(seq.actions) or not set(seq.frames) <= ids:
                raise ValueError("Invalid replay sequence frames/actions")
        if len({c.id for c in self.changes}) != len(self.changes):
            raise ValueError("Duplicate replay change IDs")
        if any(c.before not in ids or c.after not in ids for c in self.changes):
            raise ValueError("Invalid change pair frame")
        return self


def evaluate(dataset_path: Path, workflow_factory: Callable[[], Workflow]) -> dict:
    started = time.perf_counter()
    raw = dataset_path.read_bytes()
    dataset = ReplayDataset.model_validate_json(raw)
    observer = workflow_factory().observer
    screens = {}
    for sample in dataset.samples:
        data = resource_file(dataset_path.parent, sample.image).read_bytes()
        if hashlib.sha256(data).hexdigest() != sample.sha256:
            raise ValueError("Replay screenshot fingerprint mismatch: " + sample.id)
        screens[sample.id] = Screenshot.from_png(data)
    rows = []
    for sample in dataset.samples:
        observed = observer.observe(screens[sample.id])
        observed.validate_for(screens[sample.id])
        target_results = []
        for target in sample.targets:
            found = [t for t in observed.elements if t.key == target.label]
            iou = found[0].bounds.iou(target.bounds) if len(found) == 1 else 0.0
            target_results.append({"label": target.label, "iou": round(iou, 5), "passed": iou >= 0.95})
        passed = observed.classified_scene == sample.page and all(t["passed"] for t in target_results)
        rows.append({"id": sample.id, "split": sample.split, "provenance": sample.provenance,
                     "expected_page": sample.page, "passed": passed,
                     "observation": observed.model_dump(), "targets": target_results})
    sequences = []
    analyzer = ChangeAnalyzer()
    for sequence in dataset.sequences:
        workflow = workflow_factory()
        trace = []
        previous = None
        for index, frame in enumerate(sequence.frames):
            screen = Screenshot.from_png(screens[frame].png)
            observation = workflow.observer.observe(screen)
            observation.validate_for(screen)
            changes = None
            if previous is not None:
                old_screen, old_observation, old_key, old_bounds = previous
                changes = analyzer.analyze(old_screen, screen, old_observation, observation,
                                           target_key=old_key, target_bounds=old_bounds).model_dump()
            decision = workflow.propose(observation)
            SafetyPolicy().validate(decision, screen)
            action = decision.move.action + ":" + (workflow.target_key or "")
            trace.append({"frame": frame, "expected": sequence.actions[index], "actual": action,
                          "decision": decision.model_dump(), "workflow": workflow.context(), "changes": changes})
            if decision.move.action == "finish":
                workflow.validate_candidate(observation, decision)
                workflow.complete(observation)
                break
            if decision.move.action == "stop":
                break
            bounds = decision.target_bounds
            target = Box(left=bounds.left, top=bounds.top, right=bounds.right + 1, bottom=bounds.bottom + 1) if bounds else None
            previous = (screen, observation, workflow.target_key, target)
            workflow.action_executed(decision)  # Simulated acknowledgement only; no input.
        outcome = workflow.result().get("completion_outcome")
        passed = ([t["actual"] for t in trace] == sequence.actions and
                  outcome == sequence.outcome)
        sequences.append({"id": sequence.id, "passed": passed, "trace": trace,
                          "completion_outcome": outcome})
    pairs = []
    for case in dataset.changes:
        a, b = [Screenshot.from_png(screens[key].png) for key in (case.before, case.after)]
        report = analyzer.analyze(a, b, observer.observe(a), observer.observe(b),
                                  target_key=case.target_key, target_bounds=case.target_bounds)
        kinds = {event.kind for event in report.events}
        passed = set(case.expected_events) <= kinds and (case.expected_target_status is None or
                  case.expected_target_status == report.target_status)
        pairs.append({"id": case.id, "passed": passed, "report": report.model_dump()})
    groups = {name: {"correct": sum(r["passed"] for r in rows if r["split"] == name),
                     "total": sum(r["split"] == name for r in rows)}
              for name in ("calibration", "temporal", "adversarial")}
    return {"version": 2, "dataset": dataset.name,
            "dataset_sha256": hashlib.sha256(raw).hexdigest(),
            "observer_id": observer.id, "observer_fingerprint": observer.fingerprint,
            "summary": {"samples_correct": sum(r["passed"] for r in rows), "samples_total": len(rows),
                        "sequences_correct": sum(s["passed"] for s in sequences), "sequences_total": len(sequences),
                        "changes_correct": sum(c["passed"] for c in pairs), "changes_total": len(pairs),
                        "groups": groups, "elapsed_seconds": round(time.perf_counter() - started, 3)},
            "device_used": False, "remote_model_used": False, "guard_evaluated": False,
            "input_acknowledgements_simulated": True,
            "unattended_device_verified": False,
            "limitations": [dataset.notes, "Sequence acknowledgements are simulated; no independent visual guard was evaluated.",
                            "Synthetic overlays do not establish real-popup safety or real-game success rates."],
            "samples": rows, "sequences": sequences, "changes": pairs}


def save_report(report: dict, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=False)
    path = directory / "report.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path
