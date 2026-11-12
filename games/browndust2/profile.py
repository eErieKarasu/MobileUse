from games.browndust2.autonomy import AutonomousDecision, AutonomousGuard, AutonomousSession, AutonomousRequest
from games.browndust2.rules import BrownDustRules, RISK_CODES
from games.browndust2.prompts import SYSTEM_PROMPT, GUARD_PROMPT, AUTONOMOUS_PROMPT, AUTONOMOUS_GUARD_PROMPT
from runtime.application import ApplicationAdapter, ModelBinding
from models.prompts import SYSTEM_PROMPT as BASE_PROMPT, GUARD_PROMPT as BASE_GUARD


def create_adapter(request=None, *, allow_natural_stamina=False):
    if request is None:
        return ApplicationAdapter(BrownDustRules(allow_natural_stamina=allow_natural_stamina),
            ModelBinding(planner_prompt=BASE_PROMPT + SYSTEM_PROMPT, guard_prompt=BASE_GUARD + GUARD_PROMPT, risk_codes=RISK_CODES),
            policy_context={'allow_natural_stamina': allow_natural_stamina})
    if not isinstance(request, AutonomousRequest):
        raise ValueError('BrownDust2 requires its registered request adapter')
    session = AutonomousSession(request)
    return ApplicationAdapter(session.rules,
        ModelBinding(AutonomousDecision, AutonomousGuard, BASE_PROMPT + AUTONOMOUS_PROMPT, BASE_GUARD + AUTONOMOUS_GUARD_PROMPT, True, risk_codes=RISK_CODES),
        session, {'allow_natural_stamina': False})
