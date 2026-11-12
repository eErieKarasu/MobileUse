"""Game-specific action classification, resource vocabulary and scope checks."""
from core.contracts import ActionClaim, ResourceAmount
from runtime.session import SessionViolation

RISK_CODES = ('purchase','recharge','premium_stamina','gacha','dismantle','sell','delete',
              'rare_item','account_change','password_change','leave_guild','irreversible','unknown')


class BrownDustRules:
    def __init__(self, request=None, allow_natural_stamina=False):
        self.request = type(request).model_validate_json(request.model_dump_json()) if request is not None else None
        self.allow_natural_stamina = allow_natural_stamina

    def review_reason(self, decision, observation, text):
        from games.browndust2.resource_gate import review_reason
        return review_reason(decision, observation, text)

    def claim(self, value):
        from games.browndust2.autonomy import AutonomousDecision, AutonomousGuard
        if not isinstance(value, (AutonomousDecision, AutonomousGuard)):
            return ActionClaim(capability=None, units=0, resources=[], requires_receipt=False, evidence='')
        cost = value.cost
        resource_action = value.operation in {'free_reward', 'free_gacha'}
        return ActionClaim(capability='free_gacha' if value.operation == 'free_gacha' else None,
            units=cost.draw_count, resources=[ResourceAmount(resource=k, amount=v) for k, v in [
                ('diamonds', cost.premium_currency), ('draw_tickets', cost.tickets), ('cash_minor', cost.money_minor)]
                if resource_action or v not in {0, None}], requires_receipt=resource_action,
            evidence=cost.visible_evidence)

    def validate(self, value, *, guard=False):
        from games.browndust2.autonomy import AutonomousDecision, AutonomousGuard
        expected = AutonomousGuard if guard else AutonomousDecision
        autonomous = isinstance(value, (AutonomousDecision, AutonomousGuard))
        if self.request is None:
            if autonomous:
                raise SessionViolation('Autonomous output requires an explicit task contract')
            allowed = {'none', 'free'} | ({'natural_stamina'} if self.allow_natural_stamina else set())
            if guard and value.resource not in allowed:
                raise SessionViolation('Resource is not allowed: ' + value.resource)
            return set()
        if not isinstance(value, expected):
            raise SessionViolation('Autonomous task requires structured operation and cost evidence')
        operation, cost = value.operation, value.cost
        if operation in {'free_reward', 'free_gacha'} and not cost.zero_cost():
            raise SessionViolation('Autonomous action has nonzero or unknown currency, ticket or money cost')
        if operation not in {'free_reward', 'free_gacha'} and any(v not in {0, None} for v in
                (cost.premium_currency, cost.tickets, cost.money_minor)):
            raise SessionViolation('Non-resource operation declares a resource cost')
        free_draw = operation == 'free_gacha'
        if free_draw:
            if (not self.request.allow_free_gacha or cost.draw_count < 1 or
                cost.draw_count > self.request.max_free_draws or cost.free_remaining is None or
                cost.free_remaining < cost.draw_count or not cost.visible_evidence.strip() or not cost.scope_id):
                raise SessionViolation('Free draw is not authorized or lacks current zero-cost/free-count/scope evidence')
        elif cost.draw_count:
            raise SessionViolation('Non-draw action cannot declare a draw count')
        if guard:
            if not value.within_goal:
                raise SessionViolation('Independent guard found an action outside the requested goal')
            if value.resource != ('free' if operation in {'free_reward', 'free_gacha'} else 'none'):
                raise SessionViolation('Guard resource does not match the autonomous operation')
        else:
            expected_ops = {'tap': {'navigation', 'free_reward', 'free_gacha'}, 'swipe': {'navigation'},
                'back': {'navigation'}, 'wait': {'observe'}, 'finish': {'none'}, 'stop': {'none'}}
            if operation not in expected_ops[value.move.action]:
                raise SessionViolation('Action does not match its declared operation')
        return {'gacha'} if free_draw else set()

    def record_scope(self, session, guard, fingerprint):
        if guard.cost.scope_id and guard.cost.free_remaining is not None:
            session.checked_scopes[guard.cost.scope_id] = dict(remaining=guard.cost.free_remaining,
                evidence=guard.cost.visible_evidence, frame_fingerprint=fingerprint)
        if guard.coverage:
            for entry in guard.coverage.opportunities:
                session.checked_scopes[entry.id] = dict(remaining=entry.remaining,
                    evidence=entry.evidence, frame_fingerprint=fingerprint)

    def compare(self, turn, guard):
        if turn.operation == 'free_gacha' and (turn.cost.free_remaining, turn.cost.scope_id) != (
                guard.cost.free_remaining, guard.cost.scope_id):
            raise SessionViolation('Planner and guard disagree about the opportunity scope or quantity')

    def validate_completion(self, session, guard):
        if not self.request.allow_free_gacha:
            return
        coverage = guard.coverage
        if (guard.remaining_free_draws != 0 or session.attempted != session.observed or coverage is None or
                not coverage.discovery_complete or not coverage.opportunities):
            raise SessionViolation('Free-draw completion lacks results or complete opportunity coverage')
        current = {o.id: o.remaining for o in coverage.opportunities}
        if (not set(session.checked_scopes) <= set(current) or any(v != 0 for v in current.values())):
            raise SessionViolation('Free-draw completion leaves unchecked or remaining opportunities')
