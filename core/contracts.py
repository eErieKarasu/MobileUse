"""Host-owned authorization and application-independent action accounting."""
from __future__ import annotations

from pydantic import Field, model_validator
from core.schemas import Decision, GuardVerdict, StrictModel
from core.planning import PlannedDecision, EffectAssessment


class ResourceLimit(StrictModel):
    resource: str = Field(min_length=1)
    maximum: int = Field(ge=0)


class CapabilityGrant(StrictModel):
    capability: str = Field(min_length=1)
    maximum: int = Field(ge=0)


class TaskContract(StrictModel):
    goal: str = Field(min_length=1, max_length=4000)
    resources: list[ResourceLimit] = Field(default_factory=list)
    capabilities: list[CapabilityGrant] = Field(default_factory=list)
    max_plan_revisions: int = Field(default=8, ge=1, le=30)
    max_effect_waits: int = Field(default=2, ge=0, le=5)

    def to_contract(self):
        return self

    @model_validator(mode="after")
    def coherent(self):
        if not self.goal.strip():
            raise ValueError("Task goal must not be blank")
        for values, key in [(self.resources, 'resource'), (self.capabilities, 'capability')]:
            if len({getattr(v, key) for v in values}) != len(values):
                raise ValueError("Duplicate authorization entry")
        return self


class ResourceAmount(StrictModel):
    resource: str = Field(min_length=1)
    amount: int | None = Field(ge=0)


class ActionClaim(StrictModel):
    """A proposal, never authority. Unknown amounts cannot be charged safely."""
    capability: str | None
    units: int = Field(ge=0)
    resources: list[ResourceAmount]
    requires_receipt: bool
    evidence: str

    @model_validator(mode="after")
    def coherent(self):
        if len({r.resource for r in self.resources}) != len(self.resources):
            raise ValueError("Duplicate resource claim")
        if bool(self.capability) != bool(self.units):
            raise ValueError("A capability claim needs positive units")
        return self


class GoalDecision(PlannedDecision):
    operation: str
    cost: ActionClaim


class GoalGuard(GuardVerdict):
    within_goal: bool
    operation: str
    cost: ActionClaim
    previous_effect: EffectAssessment
