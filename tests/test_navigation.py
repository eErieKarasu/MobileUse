from dataclasses import replace

import pytest

from core.schemas import TargetBounds
from cli.demo import safe_guard
from app_automation.apps.browndust2.supervised_navigation import NavigationEvidence, validate_label_rows
from perception.freshness import FreshnessViolation, validate_freshness
from test_freshness import scene, bounded_tap


BOUNDS = TargetBounds(left=400, top=270, right=500, bottom=330)


def rows(text='抽抽乐', confidence=0.99, box=(410,280,490,320)):
    return {'rows':[dict(text=text, confidence=confidence, box=box)]}


def test_recognized_navigation_must_match_exact_label_and_position():
    assert len(validate_label_rows([rows(),rows(),rows()], '抽抽乐', BOUNDS)) == 3


@pytest.mark.parametrize('changed', [rows('免费'),rows('200'),rows(confidence=0.4),
                                     rows(box=(413,280,493,320)), {'rows':[]},
                                     {'rows':[rows()['rows'][0],rows()['rows'][0]]}])
def test_changed_ambiguous_low_confidence_or_moved_label_is_rejected(changed):
    with pytest.raises(ValueError):
        validate_label_rows([rows(),rows(),changed], '抽抽乐', BOUNDS)


def evidence(frames):
    return NavigationEvidence('抽抽乐', tuple(s.fingerprint for s in frames), (400,270,500,330),
                              ((410,280,490,320),)*3)


def test_verified_navigation_can_tolerate_animated_target_background():
    frames=[scene(10),scene(100,overlay=(410,280,490,320)),scene(100,overlay=(410,280,490,320))]
    decision=bounded_tap().model_copy(update={'target':'抽抽乐'})
    verdict=safe_guard(background_only_change=True,resource='none')
    result=validate_freshness(*frames,decision,verdict,0.015,evidence(frames))
    assert result['navigation_label_verified']


@pytest.mark.parametrize('resource', ['free','premium','rare','unknown'])
def test_navigation_evidence_never_exempts_resource_buttons(resource):
    frames=[scene(10),scene(100,overlay=(410,280,490,320)),scene(100,overlay=(410,280,490,320))]
    decision=bounded_tap().model_copy(update={'target':'抽抽乐'})
    with pytest.raises(FreshnessViolation):
        validate_freshness(*frames,decision,safe_guard(background_only_change=True,resource=resource),
                           0.015,evidence(frames))


def test_navigation_evidence_cannot_be_replayed_on_other_frames():
    frames=[scene(10),scene(100,overlay=(410,280,490,320)),scene(100,overlay=(410,280,490,320))]
    decision=bounded_tap().model_copy(update={'target':'抽抽乐'})
    with pytest.raises(FreshnessViolation):
        validate_freshness(*frames,decision,safe_guard(background_only_change=True,resource='none'),
                           0.015,replace(evidence(frames),fingerprints=('stale',)*3))


def test_navigation_evidence_does_not_exempt_new_popups():
    frames=[scene(10),scene(100,overlay=(410,280,490,320)),scene(100,overlay=(600,300,850,550))]
    decision=bounded_tap().model_copy(update={'target':'抽抽乐'})
    with pytest.raises(FreshnessViolation):
        validate_freshness(*frames,decision,safe_guard(background_only_change=True,resource='none'),
                           0.015,evidence(frames))
