"""Compare stage rejection/localization on the same PNGs without model/device calls."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time

ROOT_DIR = Path(__file__).resolve().parents[1]; sys.path[:0] = [str(ROOT_DIR / "src"), str(ROOT_DIR)]
from perception.pages import PageRecognizer
from perception.semantic_eval import load_dataset
from perception.template_observer import TemplatePageObserver


def compare(dataset_path: Path, semantic_report: Path | None = None) -> dict:
    root = Path(__file__).resolve().parents[1]
    dataset, screens = load_dataset(dataset_path)
    observer = TemplatePageObserver(PageRecognizer(root / "apps/browndust2/resources/detectors/mail-ui/pages.yaml"))
    aliases = {"mail_entry": "open_mail", "claim_all": "claim_all", "dismiss_reward": "dismiss_reward",
               "empty_evidence": "empty_evidence"}
    rows = []
    for sample in dataset.samples:
        started = time.monotonic()
        observation = observer.observe(screens[sample.id])
        iou = None
        if sample.target_id:
            expected = next(f for f in sample.facts if f.id == sample.target_id)
            target = next((e for e in observation.elements if e.key == aliases[sample.target_id]), None)
            iou = target.bounds.iou(expected.bounds) if target else 0
        rows.append({"id": sample.id, "split": sample.split, "expected_scene": sample.expected_scene,
            "scene": observation.classified_scene, "scene_correct": observation.classified_scene == sample.expected_scene,
            "target_iou": iou, "elapsed_ms": round((time.monotonic() - started) * 1000, 2)})
    result = {"dataset": str(dataset_path.resolve()), "device_used": False, "model_called_by_comparison": False,
        "baseline": {"observer": observer.fingerprint, "samples": rows,
            "summary": {"samples": len(rows), "scenes_correct": sum(r["scene_correct"] for r in rows)}}}
    if semantic_report:
        report = json.loads(semantic_report.read_text())
        if report["dataset_sha256"] != __import__("hashlib").sha256(dataset_path.read_bytes()).hexdigest():
            raise ValueError("Semantic report belongs to another dataset version")
        selected = {r["id"] for r in report["samples"]}
        common = [r for r in rows if r["id"] in selected]
        result.update(semantic_report=str(semantic_report.resolve()), semantic_summary=report["summary"],
            semantic_model_stats=report["model_stats"],
            common_samples={"total": len(common), "baseline_scenes_correct": sum(r["scene_correct"] for r in common),
                            "semantic_scenes_correct": report["summary"]["scenes_correct"]})
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, default=Path("data/replays/mail-facts/dataset.json"))
    parser.add_argument("--semantic-report", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    result = compare(args.dataset, args.semantic_report)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
    print(json.dumps(result["baseline"]["summary"], ensure_ascii=False))
    if "common_samples" in result: print(json.dumps(result["common_samples"], ensure_ascii=False))
