"""Isolated, recognition-only comparison on the same fingerprinted replay corpus.

Run opencv and maa in separate processes: their native OpenCV libraries may
conflict on macOS. No controllers, device discovery, actions, or model API calls.
The Maa adapter is an experiment, not an available runtime execution backend.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import sys
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]; sys.path[:0] = [str(ROOT_DIR / "src"), str(ROOT_DIR)]


class MaaDetector:
    def __init__(self, manifest: Path):
        import yaml
        from maa.library import Library
        from maa.resource import Resource
        from maa.tasker import Tasker
        from perception.pages import resource_file
        from perception.template import TemplateConfig
        from perception.screenshot import Screenshot
        if importlib.metadata.version("maafw").lstrip("v") != "5.14.3":
            raise ValueError("The recognition experiment is pinned to maafw 5.14.3")
        self.config = TemplateConfig.model_validate(yaml.safe_load(manifest.read_text()))
        if any(t.scales != [1.0] for t in self.config.templates):
            raise ValueError("Maa comparison supports only the fixed-scale calibrated manifest")
        self.resource = Resource()
        self.resource.use_cpu()
        digest = hashlib.sha256(("maafw-5.14.3-method10001:" + self.config.model_dump_json()).encode())
        for spec in self.config.templates:
            image = resource_file(manifest.parent, spec.image)
            digest.update(Screenshot.from_png(image.read_bytes()).fingerprint.encode())
            if not self.resource.post_image(image).wait().status.succeeded:
                raise ValueError("Maa failed to load a template")
        self.tasker = Tasker()
        # Deliberately bind only a resource. No Controller object is constructed.
        # This low-level integration is version-pinned and kept out of production.
        if not Library.framework().MaaTaskerBindResource(self.tasker._handle, self.resource._handle):
            raise ValueError("Maa resource binding failed")
        Tasker.set_log_dir("")
        Tasker.set_stdout_level(0)
        self.fingerprint = digest.hexdigest()

    def detect(self, screen):
        import numpy as np
        from maa.pipeline import JRecognitionType, JTemplateMatch
        from perception.types import Box, Detection, DetectionResult
        started = time.perf_counter()
        image = np.array(screen.image())[:, :, ::-1].copy()  # Maa expects BGR; no cv2 import.
        hits = []
        for spec in self.config.templates:
            roi = spec.roi or Box(left=0, top=0, right=screen.width, bottom=screen.height)
            # Maa's 10001 is 1 - TM_SQDIFF_NORMED. Method 1 has the opposite
            # score direction and is not comparable to TemplateDetector.
            param = JTemplateMatch(template=[spec.image], threshold=[spec.threshold], method=10001,
                                   roi=(roi.left, roi.top, roi.right - roi.left, roi.bottom - roi.top))
            detail = self.tasker.post_recognition(JRecognitionType.TemplateMatch, param, image).wait().get()
            if not detail or not detail.nodes or detail.nodes[0].recognition is None:
                raise ValueError("Maa returned no recognition result")
            recognition = detail.nodes[0].recognition
            if not recognition.hit:
                continue
            best = recognition.best_result
            if best.score < spec.threshold:
                raise ValueError("Maa hit score violates the configured higher-is-better threshold")
            x, y, width, height = best.box
            box = Box(left=x, top=y, right=x + width, bottom=y + height)
            identity = f"{screen.fingerprint}:{self.fingerprint}:{spec.id}:{box.model_dump_json()}"
            hits.append(Detection(candidate_id=hashlib.sha256(identity.encode()).hexdigest()[:24],
                label=spec.label, score=max(0.0, min(1.0, best.score)), bounds=box, template_id=spec.id, scale=1.0))
        return DetectionResult(backend="maafw_5.14.3_template_sqdiff", detector_fingerprint=self.fingerprint,
            screenshot_fingerprint=screen.fingerprint, width=screen.width, height=screen.height,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 3), truncated=False, detections=hits)


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", required=True, choices=["opencv", "maa"])
    parser.add_argument("--runtime-dir", type=Path, help="Isolated extracted Maa wheel/dependencies")
    parser.add_argument("--dataset", type=Path, default=root / "data/replays/browndust2-mail/dataset.json")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise ValueError("Refusing to overwrite a backend report")
    if args.backend == "maa" and args.runtime_dir:
        sys.path.insert(0, str(args.runtime_dir.resolve()))
    from perception.pages import PageRecognizer
    from perception.replay import evaluate
    from perception.template import TemplateDetector
    from perception.template_observer import TemplatePageObserver
    from app_automation.apps.browndust2.mail import MailWorkflow
    started = time.perf_counter()
    recognizer = PageRecognizer(root / "apps/browndust2/resources/detectors/mail-ui/pages.yaml",
                               detector_factory=MaaDetector if args.backend == "maa" else TemplateDetector)
    initialization = time.perf_counter() - started
    observer = TemplatePageObserver(recognizer)
    report = evaluate(args.dataset, lambda: MailWorkflow(observer))
    report["backend"] = args.backend
    if args.backend == "maa":
        backend_version = importlib.metadata.version("maafw")
    else:
        import cv2
        backend_version = cv2.__version__
    report["backend_parameters"] = {"similarity": "1 - TM_SQDIFF_NORMED",
        "method": 10001 if args.backend == "maa" else "OpenCV TM_SQDIFF_NORMED then 1-score",
        "version": backend_version}
    report["initialization_seconds"] = round(initialization, 3)
    report["backend_limitations"] = "One fixed-scale, ROI-constrained anchor per label; same page layout gate; no OCR or device performance compared."
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"backend": args.backend, "initialization_seconds": report["initialization_seconds"],
                      "summary": report["summary"], "output": str(args.output.resolve())}, ensure_ascii=False))


if __name__ == "__main__":
    main()
