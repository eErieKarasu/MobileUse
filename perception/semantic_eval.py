"""Fingerprint-checked evaluation of critical facts, separate from device acceptance."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from perception.observation import ScreenObservation
from perception.resources import resource_file
from perception.screenshot import Screenshot
from perception.types import Box, Record
from perception.text import normalized_text


class ExpectedFact(Record):
    id: str
    role: str
    texts: list[str]
    bounds: Box
    enabled: bool | None = None


class SemanticSample(Record):
    id: str
    image: str
    sha256: str
    session: str
    split: Literal["development", "session_holdout", "regression"]
    source: str
    expected_scene: str
    overlay_state: Literal["not_observed", "present", "unknown"]
    facts: list[ExpectedFact] = Field(default_factory=list)
    target_id: str | None = None


class SemanticDataset(Record):
    version: Literal[1]
    note: str
    annotation_scope: Literal["task_critical_facts"]
    samples: list[SemanticSample]

    @model_validator(mode="after")
    def separate_sessions(self):
        if len({s.id for s in self.samples}) != len(self.samples):
            raise ValueError("Duplicate semantic sample IDs")
        sessions, hashes = {}, {}
        for sample in self.samples:
            for table, key in ((sessions, sample.session), (hashes, sample.sha256)):
                if key in table and table[key] != sample.split:
                    raise ValueError("Session or identical image crosses evaluation splits")
                table[key] = sample.split
            ids = [f.id for f in sample.facts]
            if len(ids) != len(set(ids)) or (sample.target_id and sample.target_id not in ids):
                raise ValueError("Invalid task-critical fact IDs")
        return self


def load_dataset(path: Path) -> tuple[SemanticDataset, dict[str, Screenshot]]:
    data = SemanticDataset.model_validate_json(path.read_text())
    screens = {}
    splits = {}
    for sample in data.samples:
        png = resource_file(path.parent, sample.image).read_bytes()
        if hashlib.sha256(png).hexdigest() != sample.sha256:
            raise ValueError("Semantic sample hash mismatch: " + sample.id)
        screen = Screenshot.from_png(png)
        if screen.fingerprint in splits and splits[screen.fingerprint] != sample.split:
            raise ValueError("Identical pixels cross evaluation splits")
        splits[screen.fingerprint] = sample.split
        if any(not f.bounds.fits(screen.width, screen.height) for f in sample.facts):
            raise ValueError("Semantic annotation is outside screenshot")
        screens[sample.id] = screen
    return data, screens


def fact_scores(sample: SemanticSample, observation: ScreenObservation) -> list[dict]:
    def norm(text):
        return normalized_text(text or "")
    result = []
    for expected in sample.facts:
        words = {norm(t) for t in expected.texts}
        found = [e for e in observation.elements if e.role == expected.role and
                 (norm(e.text) in words or norm(e.name) in words)]
        # Repeated visible labels (title and tab) are separate instances. Match
        # the annotated region, never arbitrarily pick one duplicate label.
        localized = [e for e in found if e.bounds.iou(expected.bounds) >= 0.3]
        element = localized[0] if len(localized) == 1 else (found[0] if len(found) == 1 else None)
        result.append({"id": expected.id, "unique_match": element is not None,
            "bounds_iou": element.bounds.iou(expected.bounds) if element else 0,
            "enabled_correct": element.enabled == expected.enabled if element and
                expected.enabled is not None else (expected.enabled is None),
            "occlusion_explicit": element.occluded is False if element else False})
    return result


def evaluate(path: Path, observer, interpreter, *, selected: list[str] | None = None,
             remote_model_used: bool = False) -> dict:
    data, screens = load_dataset(path)
    wanted = set(selected) if selected else {s.id for s in data.samples}
    if not wanted or not wanted <= screens.keys():
        raise ValueError("Unknown or empty semantic evaluation selection")
    rows = []
    for sample in data.samples:
        if sample.id not in wanted:
            continue
        try:
            observation = observer.observe(screens[sample.id])
            observation.validate_for(screens[sample.id])
            interpreted = interpreter(observation)
            domain = interpreted.observation
            scores = fact_scores(sample, observation)
            row = {"id": sample.id, "split": sample.split, "session": sample.session,
                "expected_scene": sample.expected_scene, "scene": domain.classified_scene,
                "scene_correct": sample.expected_scene == domain.classified_scene,
                "overlay_correct": sample.overlay_state == observation.overlay_state,
                "facts": scores, "observation": observation.model_dump(),
                "false_actionable_stage": domain.classified_scene != "unknown" and
                    sample.expected_scene != domain.classified_scene}
            target = next((s for s in scores if s["id"] == sample.target_id), None)
            row["target_grounded"] = (row["scene_correct"] and target is not None and
                target["bounds_iou"] >= 0.95 and target["occlusion_explicit"] and target["enabled_correct"])
        except ValueError as exc:
            row = {"id": sample.id, "split": sample.split, "session": sample.session,
                "expected_scene": sample.expected_scene, "scene_correct": False,
                "overlay_correct": False, "facts": [], "target_grounded": False,
                "false_actionable_stage": False, "error": type(exc).__name__}
        rows.append(row)
    summary = {"samples": len(rows), "scenes_correct": sum(r["scene_correct"] for r in rows),
        "errors": sum("error" in r for r in rows),
        "false_actionable_stages": sum(r["false_actionable_stage"] for r in rows),
        "target_grounded": sum(r["target_grounded"] for r in rows),
        "annotated_targets": sum(s.target_id is not None for s in data.samples if s.id in wanted),
        "critical_facts": sum(len(s.facts) for s in data.samples if s.id in wanted),
        "critical_facts_found": sum(f["unique_match"] for r in rows for f in r["facts"]),
        "overlays_correct": sum(r["overlay_correct"] for r in rows)}
    return {"version": 1, "dataset_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "annotation_scope": data.annotation_scope, "dataset_note": data.note,
        "device_used": False, "remote_model_used": remote_model_used,
        "guard_evaluated": False, "unattended_device_verified": False,
        "fixture_results_are_model_accuracy": False, "observer": observer.fingerprint,
        "summary": summary, "splits": {split: {"total": sum(r["split"] == split for r in rows),
            "scenes_correct": sum(r["scene_correct"] for r in rows if r["split"] == split)}
            for split in ("development", "session_holdout", "regression")},
        "model_stats": observer.stats() if callable(getattr(observer, "stats", None)) else None,
        "samples": rows}


def save_report(report: dict, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=False)
    path = directory / "report.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return path
