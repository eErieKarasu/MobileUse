"""Adapter from calibrated template pages to the general observation contract."""
import hashlib

from perception.observation import Evidence, FrameInfo, ScreenObservation, VisualElement
from perception.pages import PageRecognizer
from perception.screenshot import Screenshot


class TemplatePageObserver:
    id = "template-pages-v1"

    def __init__(self, recognizer: PageRecognizer):
        self.recognizer = recognizer
        self.fingerprint = hashlib.sha256((self.id + ":" + recognizer.fingerprint).encode()).hexdigest()

    def observe(self, screen: Screenshot) -> ScreenObservation:
        result = self.recognizer.observe(screen)
        eligible = [c for c in result.candidates if not c.missing and not c.ambiguous]
        targets, anchors, scene = result.targets, result.evidence, None
        status = "unknown"
        if result.page != "unknown":
            status, scene = "known", result.page
        elif len(eligible) == 1:
            # Preserve local target evidence for diagnosis. A candidate scene is
            # still unknown and cannot authorize a workflow action.
            scene, anchors = eligible[0].page, eligible[0].matched
        elif len(eligible) > 1:
            status = "ambiguous"
        if status != "known":
            # Localisation evidence can survive a failed scene classification.
            # Conflicting proposals for the same key are omitted, never resolved
            # by picking the highest (uncalibrated) tool score.
            groups = {}
            for candidate in result.candidates:
                for target in candidate.targets:
                    groups.setdefault(target.label, {})[target.bounds.model_dump_json()] = target
            targets = [next(iter(values.values())) for values in groups.values() if len(values) == 1]
        producer = self.id + ":" + self.fingerprint
        evidence = [Evidence(source="template", producer=producer,
            frame_fingerprint=screen.fingerprint, detail="Matched anchor: " + anchor) for anchor in anchors]
        elements = []
        for target in targets:
            identity = f"{screen.fingerprint}:{producer}:{target.label}:{target.bounds.model_dump_json()}"
            elements.append(VisualElement(id=hashlib.sha256(identity.encode()).hexdigest()[:24],
                key=target.label, name=target.label, bounds=target.bounds,
                evidence=[Evidence(source="template", producer=producer, frame_fingerprint=screen.fingerprint,
                    region=target.bounds, score=target.match_score,
                    detail="Full target inferred from a matched anchor and reviewed offsets; not click permission")]))
        diagnostics = [result.reason]
        for candidate in result.candidates:
            diagnostics.append(f"{candidate.page}: missing={candidate.missing}; ambiguous={candidate.ambiguous}; "
                               f"layout_difference={candidate.layout_difference}; accepted={candidate.accepted}")
        observation = ScreenObservation(frame=FrameInfo.from_screen(screen), observer_id=producer,
            scene_id=scene, scene_status=status,
            overlay_state="not_observed" if status == "known" else "unknown",
            elements=elements, evidence=evidence, diagnostics=diagnostics, elapsed_ms=result.elapsed_ms)
        observation.validate_for(screen)
        return observation
