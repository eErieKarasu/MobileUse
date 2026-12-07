"""Goal planning contracts, independent of applications and transport."""
from __future__ import annotations
from typing import Literal, Annotated, Union, get_args
from dataclasses import dataclass
from functools import lru_cache
import hashlib
from pydantic import Field, model_validator, create_model
from core.schemas import Decision, GuardVerdict, StrictModel


@lru_cache(maxsize=128)
def coordinate_bound_schema(base, coordinate_space):
    """Bound every model-authored coordinate on the declared wire canvas."""
    if coordinate_space != 'normalized_1000' or not issubclass(base, Decision):
        return base
    from core.schemas import TargetBounds, Tap, TapArgs, Swipe, SwipeArgs
    coordinate = Annotated[int, Field(ge=0, le=1000)]
    bounds = create_model('NormalizedActionBounds', __base__=TargetBounds,
                          **{k:(coordinate, ...) for k in ('left','top','right','bottom')})
    tap_args = create_model('NormalizedTapArgs', __base__=TapArgs,
                            x=(coordinate,...), y=(coordinate,...))
    swipe_args = create_model('NormalizedSwipeArgs', __base__=SwipeArgs,
                              **{k:(coordinate,...) for k in ('x1','y1','x2','y2')})
    tap = create_model('NormalizedTap', __base__=Tap, args=(tap_args,...))
    swipe = create_model('NormalizedSwipe', __base__=Swipe, args=(swipe_args,...))
    moves = tuple({Tap: tap, Swipe: swipe}.get(move, move)
                  for move in get_args(base.model_fields['move'].annotation))
    return create_model(base.__name__+'_Coordinates', __base__=base,
                        move=(Union[moves],...), target_bounds=(bounds | None,...))

class Subgoal(StrictModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    goal: str = Field(min_length=1, max_length=500)
    expected_evidence: str = Field(min_length=1, max_length=800)


class PlanProposal(StrictModel):
    subgoals: list[Subgoal] = Field(min_length=1, max_length=8)
    active_subgoal: str
    revision_reason: str = Field(max_length=800)

    @model_validator(mode="after")
    def coherent(self):
        ids = [s.id for s in self.subgoals]
        if len(set(ids)) != len(ids) or self.active_subgoal not in ids:
            raise ValueError("Plan needs distinct subgoals and a valid active subgoal")
        return self


class EffectAssessment(StrictModel):
    action_id: str | None
    outcome: Literal["none", "observed", "no_effect", "unexpected"]
    subgoal_complete: bool
    evidence: str = Field(max_length=1000)

    @model_validator(mode="after")
    def coherent(self):
        if self.outcome == "none":
            if self.action_id is not None or self.subgoal_complete:
                raise ValueError("No previous effect must not invent an action or completion")
        elif not self.action_id or not self.evidence.strip():
            raise ValueError("Action effect needs an action ID and current visible evidence")
        if self.subgoal_complete and self.outcome != "observed":
            raise ValueError("Unobserved action cannot complete a subgoal")
        return self


class PlannedDecision(Decision):
    # null reuses the host's existing plan without regenerating its definitions.
    plan: PlanProposal | None
    previous_effect: EffectAssessment
    expected_effect: str = Field(max_length=1000)


@lru_cache(maxsize=128)
def effect_bound_schema(base: type[StrictModel], action_id: str | None, risk_codes: tuple[str, ...] | None = None):
    """Wire constraint for this observation turn, not an application-specific rule."""
    if 'previous_effect' not in base.model_fields:
        return base
    suffix = hashlib.sha256(repr((action_id,risk_codes)).encode()).hexdigest()[:8]
    fields = {'action_id': (Literal[action_id], ...)}
    if action_id is None:
        fields.update(outcome=(Literal['none'], ...), subgoal_complete=(Literal[False], ...))
    else:
        fields['outcome'] = (Literal['observed', 'no_effect', 'unexpected'], ...)
    effect = create_model('CurrentEffect_' + suffix, __base__=EffectAssessment, **fields)
    overrides = dict(previous_effect=(effect, ...))
    if risk_codes:
        overrides['risks'] = (list[Literal.__getitem__(risk_codes)], ...)
    return create_model(base.__name__ + '_Effect_' + suffix, __base__=base, **overrides)


@dataclass(frozen=True)
class EffectContract:
    action_id: str | None

    def context(self):
        return dict(action_id=self.action_id,
            allowed_outcomes=['observed', 'no_effect', 'unexpected'] if self.action_id else ['none'],
            instruction='Assess only this pending action. Settled history is context, not a new receipt.')
