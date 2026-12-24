"""Explicit screenshot-only evaluation. This command never constructs ADB."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from uuid import uuid4


def run(args, root: Path):
    from models.base import Reply
    from models.remote import RemoteVisionModel
    from app_automation.apps.browndust2.mail_facts import interpret_mail
    from perception.semantic_eval import evaluate, load_dataset, save_report
    from perception.vision_observer import FactDraft, FactElement, VisionBudget, VisionObservationProvider
    from core.settings import load_settings
    data, screens = load_dataset(args.dataset)
    if args.samples and (len(set(args.samples)) != len(args.samples) or
                         not set(args.samples) <= screens.keys()):
        raise ValueError("Unknown or duplicate semantic sample selection")
    budget = VisionBudget(max_calls=args.max_calls, max_seconds=args.max_seconds,
                          request_seconds=args.request_seconds if args.request_seconds is not None else 45)
    if args.fixture:
        drafts = {screens[s.id].fingerprint: FactDraft(description="Annotated contract fixture",
            overlay_state=s.overlay_state, uncertainties=[], elements=[FactElement(role=f.role,
                name=f.texts[0], text=None if f.role == "icon" else f.texts[0], bounds=f.bounds,
                enabled=f.enabled, occluded=False) for f in s.facts]) for s in data.samples}

        class FixtureModel:
            def observe_facts(self, screen, schema, timeout):
                return Reply(drafts[screen.fingerprint].model_dump_json(), 0, {}, "original_pixel")
        observer = VisionObservationProvider(FixtureModel, model_identity="annotation-fixture",
            budget=budget.model_copy(update={"max_calls": max(1, len(data.samples))}))
        config_metadata = {"mode": "annotation_fixture"}
    else:
        selected_count = len(args.samples) if args.samples else len(data.samples)
        if selected_count > budget.max_calls:
            raise ValueError("Select no more screenshots than --max-calls before a live evaluation")
        from dotenv import load_dotenv
        settings = load_settings(args.config)
        overrides = {"max_completion_tokens": args.max_completion_tokens}
        if args.request_seconds is not None:
            overrides["timeout_seconds"] = args.request_seconds
        config = settings.model.model_copy(update=overrides)
        # Revalidate overrides before loading any credentials.
        config = type(config).model_validate(config.model_dump())
        load_dotenv(args.config.resolve().parent / ".env", override=False, interpolate=False)
        observer = VisionObservationProvider(lambda: RemoteVisionModel(config),
            model_identity=config.model_dump_json(), budget=budget)
        config_metadata = {"mode": "live_model", "model": config.name,
            "coordinates": config.coordinate_space, "response_format": config.response_format,
            "request_seconds": budget.request_seconds,
            "max_completion_tokens": config.max_completion_tokens}
    try:
        report = evaluate(args.dataset, observer, interpret_mail, selected=args.samples,
                          remote_model_used=args.live_model)
        report["configuration"] = config_metadata
    finally:
        observer.close()
    stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S") + "_" + uuid4().hex[:8]
    path = save_report(report, args.output_dir / stamp)
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    print("Report: " + str(path.resolve()))
    return 0 if report["summary"]["scenes_correct"] == report["summary"]["samples"] else 1
