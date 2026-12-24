"""Action validity checks. Pixel changes request evidence, not business exceptions."""
import time
from perception.freshness import validate_freshness, FreshnessViolation
from runtime.policy import SafetyViolation


class ActionVerifier:
    def __init__(self, semantic_recheck=False):
        self.semantic_recheck = semantic_recheck

    def verify(self, engine, source, reference, reviewed, latest, decision, guard, context, step, observation):
        if decision.move.action == 'wait':
            return dict(verification='reviewed_observation_only', background_exception=False), guard
        try:
            metrics = validate_freshness(reference, reviewed, latest, decision, guard,
                                         engine.limits.pre_action_change_threshold)
            metrics['verification'] = 'pixel_continuity_with_review'
            return metrics, guard
        except FreshnessViolation:
            if not self.semantic_recheck:
                raise
        if (not guard.same_page or not guard.target_unchanged or
            (latest.width, latest.height) != (reference.width, reference.height)):
            raise FreshnessViolation('Page, target or geometry changed')
        # Re-read the actual latest full frame. No label allowlist, OCR threshold
        # reduction, motion mask, or planner assertion can approve an input.
        current_context, candidate = source.prepare_final_review(context, decision)
        final_context = {**current_context, 'observation': observation.model_dump(), '_reference_screen': reviewed,
                         'verification_phase': 'final_action_preconditions'}
        final = source.review(engine,latest,candidate,final_context,step,phase='final_guard')
        engine.log.event('final_guard', step=step, verdict=final.model_dump(),
                         frame_fingerprint=latest.fingerprint)
        if not final.same_page or not final.target_unchanged:
            raise FreshnessViolation('Final review found a changed or covered target')
        engine.policy.validate_guard(final)
        source.check_guard(decision, final)
        if decision.move.action == 'finish' and not final.completion_verified:
            raise SafetyViolation('Latest completion evidence was not verified')
        if time.monotonic() - latest.captured_at > engine.limits.max_observation_age_seconds:
            raise FreshnessViolation('Final action evidence too old')
        engine.device.assert_foreground(context['package'])
        engine.remaining()
        return dict(verification='semantic_action_preconditions', background_exception=final.background_only_change,
            evidence_frame=latest.fingerprint,
            target_difference=reference.target_difference(latest, decision.target_bounds, include_context=False)
                if decision.target_bounds is not None else None), final
