"""BrownDust2 request vocabulary and visual business evidence."""
from __future__ import annotations
from typing import Literal
import hashlib
from pydantic import Field, model_validator
from core.schemas import Decision, GuardVerdict, StrictModel
from core.planning import Subgoal, PlanProposal, EffectAssessment, PlannedDecision
from core.contracts import TaskContract, ResourceLimit, CapabilityGrant
from runtime.session import GoalSession, SessionViolation
Operation = Literal["navigation", "free_reward", "free_gacha", "observe", "none"]

class AutonomousRequest(StrictModel):
    goal: str = Field(min_length=1, max_length=4000)
    allow_free_gacha: bool = False
    max_free_draws: int = Field(default=1, ge=1, le=10)
    max_plan_revisions: int = Field(default=8, ge=1, le=30)
    max_effect_waits: int = Field(default=2, ge=0, le=5)

    @model_validator(mode="after")
    def meaningful(self):
        if not self.goal.strip():
            raise ValueError("Autonomous goal must not be blank")
        return self

    def to_contract(self):
        return TaskContract(goal=self.goal,
            resources=[ResourceLimit(resource=r, maximum=0) for r in ['diamonds', 'draw_tickets', 'cash_minor']],
            capabilities=[CapabilityGrant(capability='free_gacha', maximum=self.max_free_draws)] if self.allow_free_gacha else [],
            max_plan_revisions=self.max_plan_revisions, max_effect_waits=self.max_effect_waits)


class ActionCost(StrictModel):
    premium_currency: int | None = Field(ge=0)
    tickets: int | None = Field(ge=0)
    money_minor: int | None = Field(ge=0)
    draw_count: int = Field(ge=0, le=10)
    free_remaining: int | None = Field(ge=0, description="Visible remaining free pulls BEFORE this proposed input, never a predicted after-action count; null if unknown/not applicable")
    scope_id: str | None
    visible_evidence: str = Field(max_length=1000)

    def zero_cost(self) -> bool:
        return self.premium_currency == self.tickets == self.money_minor == 0


class Opportunity(StrictModel):
    id: str = Field(min_length=1)
    remaining: int | None = Field(ge=0)
    evidence: str = Field(min_length=1)


class ScopeCoverage(StrictModel):
    discovery_complete: bool
    opportunities: list[Opportunity]
    evidence: str = Field(min_length=1)

    @model_validator(mode='after')
    def distinct(self):
        if len({o.id for o in self.opportunities}) != len(self.opportunities):
            raise ValueError('Duplicate opportunity scope')
        return self


class AutonomousDecision(PlannedDecision):
    operation: Operation
    cost: ActionCost


class AutonomousGuard(GuardVerdict):
    within_goal: bool
    operation: Operation
    cost: ActionCost
    previous_effect: EffectAssessment
    coverage: ScopeCoverage | None
    remaining_free_draws: int | None = Field(ge=0, description="Free opportunities remaining on the CURRENT screenshot for completion verification; null if not directly established")


AutonomousViolation = SessionViolation


class AutonomousSession(GoalSession):
    """Compatibility view over the shared session; no separate execution engine."""
    def __init__(self, request):
        from games.browndust2.rules import BrownDustRules
        self.domain_request = AutonomousRequest.model_validate_json(request.model_dump_json())
        super().__init__(self.domain_request.to_contract(), BrownDustRules(self.domain_request))

    @property
    def free_draws_attempted(self):
        return self.attempted.get('free_gacha', 0)

    @property
    def free_draws_observed(self):
        return self.observed.get('free_gacha', 0)

    def context(self):
        return {**super().context(), 'authorization': self.request.model_dump(),
            'authorization_sha256': self.request_hash,
            'contract': self.domain_request.model_dump(),
            'contract_sha256': hashlib.sha256(self.domain_request.model_dump_json().encode()).hexdigest(),
            'free_draws_attempted': self.free_draws_attempted, 'free_draws_observed': self.free_draws_observed}
