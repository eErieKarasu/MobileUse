"""Build complete-control references from already reviewed historical calibration PNGs."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[1]; sys.path[:0] = [str(ROOT_DIR / "src"), str(ROOT_DIR)]
from PIL import Image


REFERENCES_DIR = Path("apps/browndust2/resources/grounding/mail")


def build(root: Path, output: Path):
    sources = root / "logs/2026-09-09/browndust2_supervised/191840_mail_reward_0fca1862"
    specs = [
        ("mail_entry", "step_001.png", (1430, 285, 1565, 395), "icon",
         ["信封", "邮件", "郵件", "邮箱", "envelope", "envelope icon", "mail", "mail icon"], [], None),
        ("claim_enabled", "step_002.png", (1435, 2810, 1845, 2914), "button", [], ["全部领取", "全部領取"], True),
        ("claim_disabled", "step_003_after.png", (1435, 2810, 1845, 2914), "button", [], ["全部领取", "全部領取"], False),
    ]
    files, references, templates, provenance = {}, [], [], []
    for id, source, box, role, names, texts, enabled in specs:
        png = (sources / source).read_bytes()
        with Image.open(io.BytesIO(png)) as image:
            if image.size != (1904, 3040): raise ValueError("Reviewed source dimensions changed")
            buffer = io.BytesIO()
            image.crop(box).save(buffer, format="PNG")
        files[id + ".png"] = buffer.getvalue()
        references.append(dict(id=id, role=role, names=names, texts=texts, enabled=enabled, bounds_kind="complete_control"))
        templates.append(dict(id=id, label=id, image=id + ".png", threshold=0.97, scales=[1.0]))
        provenance.append(dict(id=id, source=(sources / source).relative_to(root).as_posix(),
            source_sha256=hashlib.sha256(png).hexdigest(), source_bounds=list(box),
            note="Complete-control calibration region, not an action coordinate; no background layout mask"))
    for name, data in {
        "references.json":dict(version=1,detector="detector.json",references=references),
        "detector.json":dict(version=1,backend="template",nms_iou=0.3,max_detections=30,templates=templates),
        "provenance.json":dict(version=1,items=provenance),
        "runtime.json":dict(ocr_worker="tools/local-text-ocr",references=(REFERENCES_DIR / "references.json").as_posix()),
    }.items():files[name]=(json.dumps(data,ensure_ascii=False,indent=2)+'\n').encode()
    if output.exists():
        if set(p.name for p in output.iterdir()) != files.keys() or any((output/n).read_bytes()!=b for n,b in files.items()):
            raise ValueError("Existing local reference assets differ; choose a new directory")
    else:
        output.mkdir(parents=True)
        for n,b in files.items():(output/n).write_bytes(b)
    return output / "references.json"


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--output-dir",type=Path,default=REFERENCES_DIR)
    args=parser.parse_args()
    print(build(Path(__file__).resolve().parents[1],args.output_dir).resolve())
