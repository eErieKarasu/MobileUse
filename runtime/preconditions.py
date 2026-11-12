"""Cheap frame-bound checks. Background pixels are not page preconditions."""
from core.targeting import TargetCandidate
from runtime.targeting import TargetingError, corroborate_text
from perception.text import normalized_text
import unicodedata


def check_navigation(decision, reference, latest, reference_text=None, latest_text=None):
    if (reference.frame.width, reference.frame.height) != (latest.frame.width, latest.frame.height):
        raise TargetingError('Screen size or orientation changed before input')
    if reference.scene_status == latest.scene_status == 'known' and reference.scene_id != latest.scene_id:
        raise TargetingError('Observed page changed before input')
    if reference.overlay_state != 'unknown' and latest.overlay_state != 'unknown' and reference.overlay_state != latest.overlay_state:
        raise TargetingError('Observed overlay changed before input')
    if decision.move.action != 'tap':
        return
    point = decision.move.args
    hit = [e for e in reference.elements if e.role in {'button', 'icon'} and
           e.bounds.left <= point.x < e.bounds.right and e.bounds.top <= point.y < e.bounds.bottom]
    if len(hit) == 1:
        old = hit[0]
        current = next((e for e in latest.elements if e.key == old.key), None)
        if current is None or current.bounds != old.bounds or current.occluded is True or current.enabled is False or (
            current.text, current.name) != (old.text, old.name) or not (
            current.bounds.left <= point.x < current.bounds.right and current.bounds.top <= point.y < current.bounds.bottom):
            raise TargetingError('Observed control moved, changed or became unavailable')
    if reference_text is not None and latest_text is not None:
        # Decision.target may be a description ("close the Settings popup").
        # Substrings can name surrounding titles rather than the control itself.
        # Only a whole-label match is a usable negative positional anchor here.
        label = normalized_text(decision.target)
        reference_text = reference_text.model_copy(update={'spans':[
            s for s in reference_text.spans if normalized_text(s.text) == label]})
        latest_text = latest_text.model_copy(update={'spans':[
            s for s in latest_text.spans if normalized_text(s.text) == label]})
        target = TargetCandidate(name=decision.target, role='button', bounds=decision.target_bounds,
                                 enabled=None, occluded=None, evidence='Planner target, locally corroborated only when readable')
        initial = corroborate_text(decision.target, target, reference_text)
        current = corroborate_text(decision.target, target, latest_text)
        if initial == 'text_anchor_verified' and current != initial:
            raise TargetingError('Previously readable target label is no longer corroborated')


def reviewed_text_continuity(reference_text, latest_text, evidence):
    """Corroborate an already reviewed target; this never grants resource rights.

    High-confidence text quoted by the review can anchor the control. Every other
    readable span, including low-confidence price/count text, can veto continuity.
    This result reports evidence, never an approval or a resource authorization.
    """
    def label(value):
        return ''.join(c for c in normalized_text(value) if not unicodedata.category(c).startswith('P'))
    def entries(result):
        return sorted([(label(s.text),s) for s in result.spans if label(s.text)],
                      key=lambda item:(item[1].bounds.top//20,item[1].bounds.left))
    old, new = entries(reference_text), entries(latest_text)
    if not old or len(old) != len(new):
        raise TargetingError('Reviewed target text is missing or changed')
    anchored = False
    for (left,a),(right,b) in zip(old,new):
        if left != right or a.bounds.iou(b.bounds) < .6:
            raise TargetingError('Reviewed target label, price, count or text position changed')
        if len(left)>=2 and a.score>=.8 and b.score>=.8 and left in label(evidence):
            anchored = True
    return dict(labels=[value for value,_ in old], anchor_verified=anchored)
