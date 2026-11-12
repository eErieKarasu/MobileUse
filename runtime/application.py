"""Trusted adapter contracts. Adapters describe knowledge, never send input."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from core.schemas import Decision, GuardVerdict
from core.contracts import ActionClaim, GoalDecision, GoalGuard, TaskContract
from runtime.session import GoalSession, SessionViolation
from core.planning import EffectContract, effect_bound_schema
from core.targeting import intent_schema, review_schema


@dataclass(frozen=True)
class ModelBinding:
    decision_schema: type = Decision
    guard_schema: type = GuardVerdict
    planner_prompt: str = ''
    guard_prompt: str = ''
    semantic_recheck: bool = False
    effect_contract: EffectContract | None = None
    risk_codes: tuple[str, ...] = ('irreversible', 'resource_cost_unknown', 'account_change', 'privacy', 'unknown')

    @property
    def decision_response_schema(self):
        return effect_bound_schema(self.decision_schema, self.effect_contract.action_id, self.risk_codes) if self.effect_contract else self.decision_schema

    @property
    def guard_response_schema(self):
        return effect_bound_schema(self.guard_schema, self.effect_contract.action_id, self.risk_codes) if self.effect_contract else self.guard_schema

    @property
    def intent_response_schema(self):
        base = intent_schema(self.decision_schema)
        return effect_bound_schema(base, self.effect_contract.action_id, self.risk_codes) if self.effect_contract else base

    @property
    def located_review_schema(self):
        return review_schema(self.guard_response_schema)


@runtime_checkable
class ApplicationRules(Protocol):
    def claim(self, value) -> ActionClaim: ...
    def validate(self, value, *, guard: bool = False) -> set[str]: ...
    def compare(self, turn, guard) -> None: ...
    def record_scope(self, session, guard, fingerprint: str) -> None: ...
    def validate_completion(self, session, guard) -> None: ...


class GenericRules:
    """Default applications may use only host-authorized claims."""
    def claim(self, value):
        if isinstance(value, (GoalDecision, GoalGuard)):
            return value.cost
        return ActionClaim(capability=None, units=0, resources=[], requires_receipt=False, evidence='')

    def validate(self, value, *, guard=False):
        if isinstance(value, (GoalDecision, GoalGuard)):
            if guard and not value.within_goal:
                raise SessionViolation('Independent guard rejected task scope')
            action = None if guard else value.move.action
            claim = self.claim(value)
            if (claim.capability or claim.resources) and not claim.requires_receipt:
                raise SessionViolation('A resource claim requires an observed receipt')
            if claim.requires_receipt and not claim.evidence.strip():
                raise SessionViolation('Resource operation has no current evidence')
            if action in {'wait', 'finish', 'stop'} and (claim.capability or claim.resources):
                raise SessionViolation('Control decision cannot consume resources')
        if guard and value.resource not in {'none', 'free'}:
            raise SessionViolation('Resource is not allowed: ' + value.resource)
        return set()

    def record_scope(self, session, guard, fingerprint):
        pass

    def compare(self, turn, guard):
        pass

    def validate_completion(self, session, guard):
        if not guard.completion_verified:
            raise SessionViolation('Completion not independently verified')


@dataclass
class ApplicationAdapter:
    rules: ApplicationRules
    binding: ModelBinding
    session: GoalSession | None = None
    policy_context: dict | None = None

    def __post_init__(self):
        if not isinstance(self.rules, ApplicationRules):
            raise ValueError('Application rules do not implement the adapter contract')
        if (not issubclass(self.binding.decision_schema, Decision) or
                not issubclass(self.binding.guard_schema, GuardVerdict)):
            raise ValueError('Application wire schemas must extend the shared action contracts')
        if self.session is not None and self.session.rules is not self.rules:
            raise ValueError('Application session and policy must share the same rules')


def generic_adapter(request=None):
    from models.prompts import SYSTEM_PROMPT, GUARD_PROMPT, GOAL_PROMPT, GOAL_GUARD_PROMPT
    rules = GenericRules()
    if request is None:
        return ApplicationAdapter(rules, ModelBinding(planner_prompt=SYSTEM_PROMPT, guard_prompt=GUARD_PROMPT))
    if not isinstance(request, TaskContract):
        raise ValueError('Application requires a generic TaskContract or its registered request adapter')
    return ApplicationAdapter(rules, ModelBinding(GoalDecision, GoalGuard, GOAL_PROMPT, GOAL_GUARD_PROMPT, True),
                              GoalSession(request, rules))
