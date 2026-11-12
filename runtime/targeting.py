"""Geometry is evidence, separate from task permission and resource claims."""
from __future__ import annotations

import hashlib
from core.targeting import TargetLocation
from perception.text import normalized_text


class TargetingError(ValueError):
    pass


def unique_target(location: TargetLocation, screen, *, action):
    if location.status != 'located' or len(location.candidates) != 1:
        raise TargetingError('Target could not be uniquely located: ' + location.reason)
    item = location.candidates[0]
    b = item.bounds
    if not (0 <= b.left < b.right < screen.width and 0 <= b.top < b.bottom < screen.height):
        raise TargetingError('Located target is outside the current frame')
    if b.right - b.left < 8 or b.bottom - b.top < 8:
        raise TargetingError('Located target region is too small')
    if item.occluded is not False:
        raise TargetingError('Target visibility is not established')
    if action == 'tap' and (item.role not in {'button', 'icon'} or item.enabled is not True):
        raise TargetingError('A tap needs a complete enabled control, not just a text box')
    return item


def compare_target(decision, location, screen):
    actual = unique_target(location, screen, action=decision.move.action)
    a, b = decision.target_bounds, actual.bounds
    overlap = max(0, min(a.right,b.right)-max(a.left,b.left)) * max(0,min(a.bottom,b.bottom)-max(a.top,b.top))
    union = (a.right-a.left)*(a.bottom-a.top) + (b.right-b.left)*(b.bottom-b.top) - overlap
    if overlap / max(1,union) < 0.55:
        raise TargetingError('Independent target bounds disagree with the proposed control')
    if decision.move.action == 'tap':
        p = decision.move.args
        if not (b.left < p.x < b.right and b.top < p.y < b.bottom):
            raise TargetingError('Tap misses the independently located target')
    return actual


def target_record(query, item, screen):
    raw = screen.fingerprint + query + item.model_dump_json()
    return dict(element_id='target-' + hashlib.sha256(raw.encode()).hexdigest()[:16],
                frame_fingerprint=screen.fingerprint, query=query, **item.model_dump())


def corroborate_text(query, target, text):
    """A full-screen text anchor may reject a distant box; it never grants a tap."""
    # The query can include a dialog title and purpose. Corroborate the located
    # control's own name; surrounding context is not its text anchor.
    wanted = normalized_text(target.name)
    anchors = [s for s in text.spans if s.score >= .8 and len(normalized_text(s.text)) >= 2
               and normalized_text(s.text) in wanted]
    # Repeated labels need contextual disambiguation, not a guessed nearest match.
    names = {normalized_text(s.text) for s in anchors}
    if not names:
        return 'no_matching_text'
    longest = max(map(len,names))
    anchors = [s for s in anchors if len(normalized_text(s.text)) == longest]
    if len(anchors) != 1:
        return 'ambiguous_text'
    a, b = anchors[0].bounds, target.bounds
    overlap = max(0,min(a.right,b.right)-max(a.left,b.left)) * max(0,min(a.bottom,b.bottom)-max(a.top,b.top))
    if overlap / max(1,(a.right-a.left)*(a.bottom-a.top)) < .6:
        raise TargetingError('Located control does not cover its current-frame text anchor')
    return 'text_anchor_verified'
