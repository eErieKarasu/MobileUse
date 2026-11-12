"""Conservative local routing for selective resource verification, not permission.

Text can require a review, never authorize a transaction. Missing readable UI
evidence also requires review. This deliberately does not infer task routes.
"""
import re

SCENE_RESOURCE = re.compile(r'免费|免費|剩[余餘]|抽取|召[唤喚]|单次|單次|十连|十連|\bfree\b|\bdraw\b|\bpull\b', re.I)
TARGET_RESOURCE = re.compile(r'钻石|鑽石|券|充值|购买|購買|支付|消耗|兑换|兌換|领取|領取|\bclaim\b|\bbuy\b|\btickets?\b|\bdiamonds?\b|[¥￥$]|\d+\s*[次抽]', re.I)


def review_reason(decision, observation, text):
    if decision.move.action != 'tap':
        return None
    items = [(e.text or e.name, e.bounds) for e in observation.elements if e.text or e.name]
    if text:
        items.extend((s.text, s.bounds) for s in text.spans if s.score >= .8)
    if not items:
        return 'unreadable_resource_context'
    if any(SCENE_RESOURCE.search(label) for label, _ in items):
        return 'visible_resource_context'
    b = decision.target_bounds
    pad = max(24, observation.frame.width*.015)
    for label, bounds in items:
        nearby = b and not (bounds.right < b.left-pad or bounds.left > b.right+pad or
                            bounds.bottom < b.top-pad or bounds.top > b.bottom+pad)
        if nearby and TARGET_RESOURCE.search(label):
            return 'visible_resource_target'
    # The proposal may add doubt; its absence of doubt never overrides local UI.
    if SCENE_RESOURCE.search(decision.target) or TARGET_RESOURCE.search(decision.target):
        return 'proposed_resource_target'
    return None
