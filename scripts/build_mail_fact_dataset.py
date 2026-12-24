"""Build reviewed task-critical annotations from existing recordings; never use ADB."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys

ROOT_DIR = Path(__file__).resolve().parents[1]; sys.path[:0] = [str(ROOT_DIR / "src"), str(ROOT_DIR)]
from perception.semantic_eval import SemanticDataset


def build(root: Path, output: Path) -> Path:
    if output.exists():
        raise ValueError("Semantic dataset destination must be new")
    fields = ("left", "top", "right", "bottom")

    def fact(id, role, texts, bounds, enabled=None):
        return dict(id=id, role=role, texts=texts, bounds=dict(zip(fields, bounds)), enabled=enabled)
    home = [fact("mail_entry", "icon", ["信封", "邮件", "郵件", "邮箱", "envelope", "mail"],
                 [1430, 285, 1565, 395], True)]
    title = fact("ordinary_title", "text", ["普通邮箱", "普通郵箱"], [50, 205, 405, 270])
    claim = fact("claim_all", "button", ["全部领取", "全部領取"], [1435, 2810, 1845, 2914], True)
    available = [title, claim, fact("counter", "text", ["5/100"], [1720, 2565, 1860, 2625])]
    reward = [fact("reward_title", "text", ["REWARD"], [790, 1075, 1120, 1185]),
              fact("dismiss_reward", "text", ["点击画面即可返回", "點擊畫面即可返回"], [760, 2275, 1140, 2370])]
    empty = [title, {**claim, "enabled": False},
             fact("empty_evidence", "text", ["尚未收到邮件", "尚未收到郵件"], [785, 1420, 1120, 1525]),
             fact("counter", "text", ["0/100"], [1720, 2565, 1860, 2625])]
    samples = []

    def add(id, source, session, split, scene, facts, target=None, overlay="not_observed"):
        source_path = root / "logs/2026-09-09" / source
        png = source_path.read_bytes()
        samples.append(dict(id=id, image="screens/" + id + ".png", sha256=hashlib.sha256(png).hexdigest(),
            session=session, split=split, source=source_path.relative_to(root).as_posix(),
            expected_scene=scene, overlay_state=overlay, facts=facts, target_id=target))
    session = "191840_mail_reward_0fca1862"
    for id, file, scene, facts, target, overlay in [
        ("home", "step_001.png", "home", home, "mail_entry", "not_observed"),
        ("mail_temporal", "step_001_after.png", "mail_available", available, "claim_all", "not_observed"),
        ("mail_available", "step_002.png", "mail_available", available, "claim_all", "not_observed"),
        ("reward_temporal", "step_002_after.png", "reward", reward, "dismiss_reward", "present"),
        ("reward", "step_003.png", "reward", reward, "dismiss_reward", "present"),
        ("mail_empty", "step_003_after.png", "mail_empty", empty, "empty_evidence", "not_observed"),
    ]:
        add(id, f"browndust2_supervised/{session}/{file}", session, "regression", scene, facts, target, overlay)
    add("home_temporal", "browndust2/191537_mail_reward_0df2e739/step_001.png",
        "191537_mail_reward_0df2e739", "regression", "home", home, "mail_entry")
    add("home_development", "browndust2/184800_mail_reward_36f7d7d0/step_001.png",
        "184800_mail_reward_36f7d7d0", "development", "home", home, "mail_entry")
    add("restaurant", "browndust2/183537_mail_reward_ff026a30/step_001.png",
        "183537_mail_reward_ff026a30", "session_holdout", "unknown", [])
    add("other_menu", "free_draw_supervised/1788955078641692000.png",
        "free_draw_supervised", "session_holdout", "unknown", [], overlay="present")
    add("other_session_home", "free_draw_supervised/1788954992641651000.png",
        "free_draw_supervised", "session_holdout", "home", home, "mail_entry")
    dataset = SemanticDataset.model_validate(dict(version=1, annotation_scope="task_critical_facts",
        note="Manual code-agent review of historical PNGs. Session-disjoint splits; no random frame splitting. "
             "Seven prior mail regression frames remain regression, including the two known animation failures. "
             "Only one complete mail-claim recording exists: no independent held-out mail-claim session. "
             "Annotations cover task-critical facts, not all UI objects; holdout negatives test rejection only. "
             "Boxes reuse reviewed full-control/mail text regions; IoU>=0.95 is an action-grounding gate, "
             "not a claim that annotation edges are pixel-perfect. No training/model tuning performed.",
        samples=samples))
    (output / "screens").mkdir(parents=True)
    for s in dataset.samples:
        shutil.copyfile(root / s.source, output / s.image)
    path = output / "dataset.json"
    path.write_text(dataset.model_dump_json(indent=2) + "\n")
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=Path("data/replays/mail-facts"))
    args = parser.parse_args()
    print(build(Path(__file__).resolve().parents[1], args.output_dir).resolve())
