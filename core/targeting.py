"""Semantic action intent and independently located, frame-scoped targets."""
from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
from typing import Literal, Annotated

from pydantic import Field, create_model, model_validator

from core.schemas import StrictModel, TargetBounds, EmptyArgs, Swipe, Wait, Control


class TapIntent(StrictModel):
    action: Literal['tap']
    args: EmptyArgs


class TargetCandidate(StrictModel):
    name: str = Field(min_length=1, max_length=300,
                      description='The target control own visible name or concise icon identity; exclude surrounding titles and action purpose')
    role: Literal['button', 'icon', 'text', 'unknown']
    bounds: TargetBounds
    enabled: bool | None
    occluded: bool | None
    evidence: str = Field(min_length=1, max_length=1000)


class TargetLocation(StrictModel):
    status: Literal['located', 'ambiguous', 'not_found']
    candidates: list[TargetCandidate] = Field(max_length=8)
    reason: str = Field(min_length=1, max_length=1000)

    @model_validator(mode='after')
    def coherent(self):
        if self.status == 'located' and len(self.candidates) != 1:
            raise ValueError('A located target must be unique')
        return self


@lru_cache(maxsize=64)
def intent_schema(decision_schema):
    # Retain the application's plan/cost/effect types, but no guessed tap geometry.
    fields = {name: (field.annotation, deepcopy(field))
              for name, field in decision_schema.model_fields.items()}
    fields.update(move=(TapIntent | Swipe | Wait | Control, ...), target_bounds=(type(None), ...))
    return create_model('TargetIntent_' + decision_schema.__name__, __base__=StrictModel, **fields)


@lru_cache(maxsize=4)
def location_schema(coordinate_space):
    if coordinate_space == 'original_pixel':
        return TargetLocation
    if coordinate_space != 'normalized_1000':
        raise ValueError('Unknown target coordinate convention')
    coordinate = Annotated[int,Field(ge=0,le=1000)]
    bounds = create_model('NormalizedTargetBounds',__base__=TargetBounds,
        **{name:(coordinate,...) for name in ('left','top','right','bottom')})
    candidate = create_model('NormalizedTargetCandidate',__base__=TargetCandidate,bounds=(bounds,...))
    return create_model('NormalizedTargetLocation',__base__=TargetLocation,
        candidates=(list[candidate],Field(max_length=8)))


@lru_cache(maxsize=128)
def review_schema(guard_schema, location_type=TargetLocation):
    return create_model('LocatedReview_' + guard_schema.__name__, __base__=StrictModel,
                        verdict=(guard_schema, ...), target_location=(location_type, ...))


def location_to_pixels(location, screen):
    data = location.model_dump()
    for candidate in data['candidates']:
        for key in ('left', 'right', 'top', 'bottom'):
            value = candidate['bounds'][key]
            if not 0 <= value <= 1000:
                raise ValueError('Locator coordinates must be within 0..1000')
            extent = screen.width if key in ('left', 'right') else screen.height
            candidate['bounds'][key] = round(value * (extent - 1) / 1000)
    return TargetLocation.model_validate(data)
