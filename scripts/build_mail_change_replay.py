"""Add reviewed change-evidence assertions to the existing local mail corpus.

The images and old manifest are preserved. This only creates a new manifest in
the same directory, so image paths retain the original confinement boundary.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[1]; sys.path[:0] = [str(ROOT_DIR / "src"), str(ROOT_DIR)]

from perception.replay import ReplayDataset


def build(source: Path, output: Path) -> Path:
    if output.resolve().parent != source.resolve().parent:
        raise ValueError("Change manifest must share its source image directory")
    data = json.loads(source.read_text())
    original = ReplayDataset.model_validate(data)
    cases = [
        {"id": "home-animation", "before": "home", "after": "home_temporal", "target_key": "open_mail",
         "expected_events": ["scene_evidence_changed", "unexplained_visual_change"], "expected_target_status": "stable_evidence"},
        {"id": "reward-animation", "before": "reward", "after": "reward_temporal", "target_key": "dismiss_reward",
         "expected_events": ["scene_evidence_changed", "unexplained_visual_change"], "expected_target_status": "stable_evidence"},
        {"id": "modal-away-from-target", "before": "mail_available", "after": "mail_popup", "target_key": "claim_all",
         "expected_events": ["scene_evidence_changed", "unexplained_visual_change"], "expected_target_status": "stable_evidence"},
        {"id": "claim-covered", "before": "mail_available", "after": "claim_occluded", "target_key": "claim_all",
         "expected_events": ["element_disappeared", "target_pixels_changed"], "expected_target_status": "missing"},
        {"id": "completion-counter-lost", "before": "mail_empty", "after": "counter_missing", "target_key": "empty_evidence",
         "expected_events": ["scene_evidence_changed", "unexplained_visual_change"], "expected_target_status": "stable_evidence"},
        {"id": "return-hint-covered", "before": "reward", "after": "reward_continue_missing", "target_key": "dismiss_reward",
         "expected_events": ["element_disappeared", "target_pixels_changed"], "expected_target_status": "missing"},
        {"id": "orientation-changed", "before": "mail_available", "after": "rotated", "target_key": "claim_all",
         "expected_events": ["geometry_changed"], "expected_target_status": "unresolved"},
    ]
    ids = {sample.id for sample in original.samples}
    if any(case["before"] not in ids or case["after"] not in ids for case in cases):
        raise ValueError("Source is not the reviewed mail replay corpus")
    data["changes"] = cases
    data["notes"] += " Change assertions describe evidence only and never grant permission."
    ReplayDataset.model_validate(data)
    with output.open("x", encoding="utf-8") as out:
        out.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return output


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=root / "data/replays/browndust2-mail/dataset.json")
    parser.add_argument("--output", type=Path, default=root / "data/replays/browndust2-mail/dataset-changes-20261030.json")
    args = parser.parse_args()
    print(build(args.source, args.output))
