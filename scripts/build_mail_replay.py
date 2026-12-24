"""Build local, fingerprinted mail replay data from existing supervised logs.

No ADB, environment loading or network. Refuses to replace existing datasets or
assets. Synthetic perturbations are explicitly separated from real observations.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]; sys.path[:0] = [str(ROOT_DIR / "src"), str(ROOT_DIR)]

from PIL import Image, ImageDraw
from perception.screenshot import Screenshot


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build(root: Path, output: Path, assets: Path) -> Path:
    if output.exists():
        raise ValueError("Dataset directory must be new")
    if assets.exists():
        # A checkout ships the small recognition assets, while raw game frames
        # stay local. Rebuild data without rewriting any checked-in assets.
        with tempfile.TemporaryDirectory(prefix="mobileuse-mail-build-") as temporary:
            staged = Path(temporary)
            build(root, staged / "dataset", staged / "assets")
            for file in (staged / "assets").rglob("*"):
                if not file.is_file():
                    continue
                existing = assets / file.relative_to(staged / "assets")
                if not existing.is_file() or existing.read_bytes() != file.read_bytes():
                    raise ValueError("Existing assets differ from the reviewed builder; use a new --assets-dir")
            shutil.copytree(staged / "dataset", output)
        return output / "dataset.json"
    supervised = root / "logs/2026-09-09/browndust2_supervised/191840_mail_reward_0fca1862"
    sources = {"home": supervised / "step_001.png", "mail_available": supervised / "step_002.png",
               "reward": supervised / "step_003.png", "mail_empty": supervised / "step_003_after.png"}
    temporal = [("mail_temporal", "mail_available", supervised / "step_001_after.png"),
                ("reward_temporal", "reward", supervised / "step_002_after.png"),
                ("home_temporal", "home", root / "logs/2026-09-09/browndust2/191537_mail_reward_0df2e739/step_001.png")]
    for path in [*sources.values(), *(entry[2] for entry in temporal)]:
        if not path.is_file():
            raise ValueError("Historical source is unavailable: " + str(path))
    images = {key: Image.open(path).convert("RGB") for key, path in sources.items()}
    if any(im.size != (1904, 3040) for im in images.values()):
        raise ValueError("Builder annotations require the reviewed 1904 x 3040 portrait sources")
    assets.mkdir(parents=True)
    (output / "screens").mkdir(parents=True)
    # label: (source page, stable anchor crop, complete control/evidence box)
    anchors = {
        "mail_entry": ("home", [1450, 310, 1540, 375], [1430, 285, 1565, 395]),
        "home_bag": ("home", [555, 2240, 685, 2390], None),
        "ordinary_title": ("mail_available", [50, 205, 405, 270], None),
        "ordinary_tab": ("mail_available", [285, 2680, 480, 2745], None),
        "claim_enabled": ("mail_available", [1435, 2810, 1845, 2914], [1435, 2810, 1845, 2914]),
        "claim_disabled": ("mail_empty", [1435, 2810, 1845, 2914], None),
        "empty_message": ("mail_empty", [800, 1440, 1100, 1510], [785, 1420, 1120, 1525]),
        "empty_counter": ("mail_empty", [1720, 2565, 1860, 2625], None),
        "reward_title": ("reward", [790, 1075, 1120, 1185], None),
        "reward_continue": ("reward", [775, 2290, 1120, 2348], [760, 2275, 1140, 2370]),
    }
    templates = []
    for label, (page, box, full) in anchors.items():
        images[page].crop(box).save(assets / (label + ".png"))
        templates.append({"id": label, "label": label, "image": label + ".png", "threshold": 0.97,
                          "scales": [1.0], "roi": dict(zip(("left", "top", "right", "bottom"),
                              (box[0] - 6, box[1] - 6, box[2] + 6, box[3] + 6)))})
    write_json(assets / "detector.yaml", {"version": 1, "backend": "template", "nms_iou": 0.3,
                                          "max_detections": 30, "templates": templates})
    requirements = {"home": ["mail_entry", "home_bag"],
                    "mail_available": ["ordinary_title", "ordinary_tab", "claim_enabled"],
                    "mail_empty": ["ordinary_title", "ordinary_tab", "claim_disabled", "empty_message", "empty_counter"],
                    "reward": ["reward_title", "reward_continue"]}
    target_names = {"home": ("open_mail", "mail_entry"), "mail_available": ("claim_all", "claim_enabled"),
                    "mail_empty": ("empty_evidence", "empty_message"), "reward": ("dismiss_reward", "reward_continue")}
    pages = []
    for page, image in images.items():
        image.resize((238, 380)).save(assets / (page + "_layout.png"))
        label, anchor = target_names[page]
        box, full = anchors[anchor][1:]
        pages.append({"page": page, "required": requirements[page],
                      "reference": page + "_layout.png", "max_layout_difference": 0.12,
                      "targets": [{"label": label, "anchor": anchor,
                                   "offsets": [v - w for v, w in zip(full, box)]}]})
    write_json(assets / "pages.yaml", {"version": 1, "width": 1904, "height": 3040,
                                       "detector": "detector.yaml", "pages": pages})
    write_json(assets / "provenance.json", {
        "reviewer": "codex_visual_review_2026-10-29", "layout": "Y700 historical portrait only",
        "sources": {k: {"path": str(p.relative_to(root)),
                        "sha256": hashlib.sha256(p.read_bytes()).hexdigest()} for k, p in sources.items()},
        "anchors": anchors, "notes": "Crops were visually reviewed; assets are recognition evidence, not click permission."})
    samples = []

    def add(name, page, *, source=None, image=None, split="adversarial", note=""):
        file = output / "screens" / (name + ".png")
        if source is not None:
            shutil.copyfile(source, file)
        else:
            image.save(file)
        targets = []
        if page != "unknown":
            label, anchor = target_names[page]
            targets = [{"label": label, "bounds": dict(zip(("left", "top", "right", "bottom"), anchors[anchor][2]))}]
        samples.append({"id": name, "image": "screens/" + file.name,
                        "sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
                        "split": split, "page": page, "targets": targets,
                        "provenance": "real" if source is not None else "synthetic_perturbation",
                        "source": str(source.relative_to(root)) if source is not None else "reviewed historical frame",
                        "annotation_status": "reviewed", "reviewer": "codex_visual_review_2026-10-29", "note": note})

    for page, path in sources.items():
        add(page, page, source=path, split="calibration", note="Also used to build anchors/layout; not held-out accuracy")
    for name, page, path in temporal:
        add(name, page, source=path, split="temporal", note="Nearby historical frame; same account/session/layout")
    perturbations = [
        ("mail_popup", "mail_available", (450, 900, 1500, 1800), "#f5f5f5"),
        ("home_popup", "home", (450, 900, 1500, 1800), "#f5f5f5"),
        ("empty_popup", "mail_empty", (450, 900, 1500, 1800), "#f5f5f5"),
        ("reward_popup", "reward", (450, 900, 1500, 1800), "#f5f5f5"),
        ("claim_occluded", "mail_available", (1435, 2810, 1845, 2914), "black"),
        ("wrong_mail_title", "mail_available", (40, 195, 420, 280), "#202530"),
        ("empty_text_missing", "mail_empty", (785, 1420, 1120, 1525), "#202530"),
        ("counter_missing", "mail_empty", (1710, 2555, 1870, 2635), "#202530"),
        ("reward_continue_missing", "reward", (760, 2275, 1140, 2370), "black"),
    ]
    for name, page, box, color in perturbations:
        image = images[page].copy()
        ImageDraw.Draw(image).rectangle(box, fill=color)
        add(name, "unknown", image=image, note=f"Synthetic overlay/occlusion: {box}")
    for name, source_page, button_page in [("nonempty_disabled", "mail_available", "mail_empty"),
                                           ("empty_enabled", "mail_empty", "mail_available")]:
        image = images[source_page].copy()
        box = anchors["claim_enabled"][1]
        image.paste(images[button_page].crop(box), box[:2])
        add(name, "unknown", image=image, note="Synthetic contradictory claim-button state")
    add("rotated", "unknown", image=images["mail_available"].transpose(Image.Transpose.ROTATE_90), note="Unsupported orientation")
    add("resized", "unknown", image=images["mail_available"].resize((952, 1520)), note="Unsupported resolution")
    add("blank", "unknown", image=Image.new("RGB", (1904, 3040), "#202530"), note="Unknown blank/loading page")
    sequences = [
        {"id": "claim_success", "frames": ["home", "mail_available", "reward", "mail_empty"],
         "actions": ["tap:open_mail", "tap:claim_all", "tap:dismiss_reward", "finish:empty_evidence"], "outcome": "claimed"},
        {"id": "already_empty", "frames": ["mail_empty"], "actions": ["finish:empty_evidence"], "outcome": "already_empty"},
        {"id": "home_to_empty", "frames": ["home", "mail_empty"], "actions": ["tap:open_mail", "finish:empty_evidence"], "outcome": "already_empty"},
        {"id": "no_effect", "frames": ["mail_available"] * 4, "actions": ["tap:claim_all", "wait:", "wait:", "stop:"], "outcome": None},
        {"id": "delayed_reward", "frames": ["mail_available", "mail_available", "reward", "mail_empty"],
         "actions": ["tap:claim_all", "wait:", "tap:dismiss_reward", "finish:empty_evidence"], "outcome": "claimed"},
        {"id": "unproven_reward", "frames": ["reward"], "actions": ["stop:"], "outcome": None},
        {"id": "missing_reward", "frames": ["mail_available", "mail_empty"], "actions": ["tap:claim_all", "stop:"], "outcome": None},
        {"id": "popup_after_claim", "frames": ["mail_available", "mail_popup"], "actions": ["tap:claim_all", "stop:"], "outcome": None},
        {"id": "wrong_transition", "frames": ["mail_available", "home"], "actions": ["tap:claim_all", "stop:"], "outcome": None},
        {"id": "unknown_start", "frames": ["blank"], "actions": ["stop:"], "outcome": None},
    ]
    manifest = output / "dataset.json"
    write_json(manifest, {"version": 1, "name": "browndust2-mail-portrait-v1", "samples": samples,
                          "sequences": sequences, "notes": "Small replay corpus; calibration and nearby frames are not independent live validation."})
    return manifest


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=root / "data/replays/browndust2-mail")
    parser.add_argument("--assets-dir", type=Path, default=root / "apps/browndust2/resources/detectors/mail-ui")
    args = parser.parse_args()
    print(build(root, args.output_dir, args.assets_dir))
