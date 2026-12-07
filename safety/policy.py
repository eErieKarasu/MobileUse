"""Compatibility facade for the original BrownDust2-oriented policy API.
Production composition supplies adapters to runtime.policy directly.
"""
from runtime.policy import SafetyPolicy as GenericSafetyPolicy, SafetyViolation

BASE_FORBIDDEN = frozenset({'purchase','recharge','premium_stamina','gacha','dismantle','sell',
    'delete','rare_item','account_change','password_change','leave_guild','irreversible','unknown'})

class SafetyPolicy(GenericSafetyPolicy):
    def __init__(self, min_confidence=0.9, blocked_regions=None, allow_natural_stamina=False, autonomous_request=None):
        from app_automation.composition import application_adapter
        adapter=application_adapter('browndust2', autonomous_request, allow_natural_stamina=allow_natural_stamina)
        super().__init__(min_confidence, blocked_regions, adapter=adapter)
        self.allow_natural_stamina=allow_natural_stamina
        self.autonomous_request=autonomous_request
