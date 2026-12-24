"""Offline local evidence evaluation. No credentials, remote calls or device APIs."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import Path
from uuid import uuid4


def run(args, root: Path):
    from app_automation.apps.browndust2.mail_facts import interpret_mail
    from perception.grounding import GroundedObservationProvider, LocalGrounder, ReferenceLocator
    from perception.observation import FrameInfo, ScreenObservation
    from perception.semantic_eval import evaluate, load_dataset, save_report
    from perception.text import MacVisionTextBackend
    from perception.vision_observer import FactDraft, FactElement, VisionObservationProvider
    from models.base import Reply

    data, screens = load_dataset(args.dataset)
    text = MacVisionTextBackend(args.ocr_worker)
    references = ReferenceLocator(args.references)
    selected = None
    if args.fixture:
        # Modestly imprecise proposals exercise local localization; GT stays fixed.
        from perception.types import Box
        drafts = {}
        for sample in data.samples:
            screen = screens[sample.id]
            elements = []
            for fact in sample.facts:
                b = fact.bounds
                dx, dy = max(2, (b.right - b.left) // 15), max(2, (b.bottom - b.top) // 15)
                box = Box(left=max(0,b.left-dx), top=max(0,b.top-dy),
                          right=min(screen.width,b.right+dx), bottom=min(screen.height,b.bottom+dy))
                elements.append(FactElement(role=fact.role, name=fact.texts[0],
                    text=None if fact.role == "icon" else fact.texts[0], bounds=box,
                    enabled=fact.enabled, occluded=False))
            drafts[screen.fingerprint] = FactDraft(description="Annotated coarse semantic fixture",
                overlay_state=sample.overlay_state, elements=elements, uncertainties=[])
        class Fixture:
            def observe_facts(self, screen, schema, timeout):
                return Reply(drafts[screen.fingerprint].model_dump_json(),0,{},"original_pixel")
        from perception.vision_observer import VisionBudget
        observer = VisionObservationProvider(Fixture,model_identity="coarse-annotation-fixture",
            budget=VisionBudget(max_calls=max(1,len(data.samples)),max_seconds=600))
        mode = "annotated_semantic_fixture_real_local_evidence"
    else:
        report = json.loads(args.from_report.read_text())
        if report["dataset_sha256"] != hashlib.sha256(args.dataset.read_bytes()).hexdigest():
            raise ValueError("Prior semantic report belongs to another dataset version")
        stored = {row["id"]: ScreenObservation.model_validate(row["observation"])
                  for row in report["samples"] if "observation" in row}
        if not stored or not stored.keys() <= screens.keys():
            raise ValueError("Prior report has no usable matching observations")
        selected = list(stored)
        by_fingerprint = {}
        for id, value in stored.items():
            if (value.frame.fingerprint,value.frame.width,value.frame.height) != (
                    screens[id].fingerprint,screens[id].width,screens[id].height):
                raise ValueError("Recorded observations do not match historical PNG pixels")
            by_fingerprint[value.frame.fingerprint] = value
        class Recorded:
            id = "recorded-png-facts-v1"
            fingerprint = id + ":" + hashlib.sha256(args.from_report.read_bytes()).hexdigest()
            def observe(self, screen):
                value = by_fingerprint[screen.fingerprint]
                return ScreenObservation.model_validate({**value.model_dump(), "frame": FrameInfo.from_screen(screen),
                    "diagnostics":[*value.diagnostics,"Offline exact-PNG replay, not a current device observation"]})
        observer = Recorded()
        mode = "recorded_model_facts_real_local_evidence"
    before = evaluate(args.dataset,observer,interpret_mail,selected=selected)
    grounded = GroundedObservationProvider(observer,LocalGrounder(text,references),local_seconds=args.local_seconds)
    after = evaluate(args.dataset,grounded,interpret_mail,selected=selected)
    after.update(local_evidence_used=True,semantic_source=mode,baseline_summary=before["summary"],
        model_requeried=False,ocr_worker_fingerprint=text.fingerprint,
        ocr_calls=text.calls,ocr_cache_hits=text.cache_hits)
    after["baseline_samples"]=[{k:row.get(k) for k in ("id","scene","scene_correct","facts","target_grounded")}
                               for row in before["samples"]]
    stamp=datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")+"_"+uuid4().hex[:8]
    file=save_report(after,args.output_dir/stamp)
    print(json.dumps(after["summary"],ensure_ascii=False,indent=2))
    print("Report: "+str(file.resolve()))
    return 0 if (after["summary"]["errors"]==0 and
                 after["summary"]["scenes_correct"]==after["summary"]["samples"]) else 1
