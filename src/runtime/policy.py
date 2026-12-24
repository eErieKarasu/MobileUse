"""Generic geometry, authorization, and review policy."""
from core.schemas import Decision
from runtime.session import SessionViolation


class SafetyViolation(RuntimeError):
    pass


class LowConfidence(SafetyViolation):
    """Reject the candidate; a goal planner may observe and choose again."""

    def __init__(self, message='Low confidence', *, confidence=None, min_confidence=None):
        super().__init__(message)
        self.confidence = confidence
        self.min_confidence = min_confidence


class InvalidGeometry(SafetyViolation):
    """The candidate was not dispatched; its coordinates can be corrected."""


class SafetyPolicy:
    def __init__(self, min_confidence=0.9, blocked_regions=None, *, adapter=None):
        from runtime.application import generic_adapter
        self.min_confidence = min_confidence
        self.blocked_regions = blocked_regions or []
        self.adapter = adapter or generic_adapter()

    def context(self):
        return dict(self.adapter.policy_context or {})

    def _check(self, value, *, guard=False, stage=None):
        expected = self.adapter.binding.guard_schema if guard else self.adapter.binding.decision_schema
        if type(value) is not expected:
            raise SafetyViolation('Structured output does not match the authorized execution contract')
        try:
            allowed_risks = self.adapter.rules.validate(value, guard=guard)
            if self.adapter.session is not None:
                self.adapter.session.validate_claim(self.adapter.rules.claim(value), stage=stage,
                                                    operation=value.operation)
        except (SessionViolation, ValueError) as exc:
            raise SafetyViolation(str(exc)) from exc
        if set(value.risks) - allowed_risks:
            raise SafetyViolation(('Visual guard rejected action: ' if guard else 'Planner reported risk: ') + ', '.join(value.risks))

    def validate(self, decision, screen, *, stage=None):
        self._check(decision, stage=stage)
        if decision.confidence < self.min_confidence:
            raise LowConfidence('Low confidence', confidence=decision.confidence, min_confidence=self.min_confidence)
        move, bounds = decision.move, decision.target_bounds
        if move.action in decision.required_target_actions and bounds is None:
            raise InvalidGeometry('Missing complete target bounding box')
        if bounds is not None:
            if not (0 <= bounds.left < bounds.right < screen.width and 0 <= bounds.top < bounds.bottom < screen.height):
                raise InvalidGeometry('Invalid target bounding box')
            if bounds.right - bounds.left < 8 or bounds.bottom - bounds.top < 8:
                raise InvalidGeometry('Target bounding box is too small')
            if move.action == 'tap' and not (bounds.left <= move.args.x <= bounds.right and bounds.top <= move.args.y <= bounds.bottom):
                raise InvalidGeometry('Tap falls outside its target bounding box')
        points = [(move.args.x, move.args.y)] if move.action == 'tap' else (
            [(move.args.x1, move.args.y1), (move.args.x2, move.args.y2)] if move.action == 'swipe' else [])
        for x, y in points:
            if not (0 <= x < screen.width and 0 <= y < screen.height):
                raise InvalidGeometry('Coordinates outside screenshot')
        if points:
            xs, ys = [x / screen.width for x, _ in points], [y / screen.height for _, y in points]
            for left, top, right, bottom in self.blocked_regions:
                if min(xs) <= right and max(xs) >= left and min(ys) <= bottom and max(ys) >= top:
                    raise SafetyViolation('Action intersects a configured protected region')
        if move.action in {'tap', 'swipe'} and not decision.target.strip():
            raise SafetyViolation('Missing action target')
        if move.action == 'finish' and not decision.completion_evidence.strip():
            raise SafetyViolation('Missing completion evidence')

    def validate_guard(self, guard, *, stage=None):
        if not (guard.allow and guard.screen_safe and guard.target_safe):
            raise SafetyViolation('Visual guard rejected action: ' + guard.reason)
        self._check(guard, guard=True, stage=stage)
