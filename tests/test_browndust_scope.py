import json
from pathlib import Path
import pytest
from examples.autonomous_ui import SyntheticUI, ScriptedPlanningModel, ScriptedIndependentGuard
from app_automation.config import load_game
from app_automation.apps.browndust2.autonomy import AutonomousRequest, AutonomousGuard, Opportunity, ScopeCoverage
from core.settings import Limits, Settings
from tasks.runner import run_tasks
from tasks.skills import PROJECT_ROOT


@pytest.mark.parametrize('case', ['incomplete_discovery', 'remaining_other_pool', 'omitted_known_pool', 'missing_coverage'])
def test_one_exhausted_pool_does_not_complete_all_daily_opportunities(tmp_path, case):
    class Guard(ScriptedIndependentGuard):
        def review(self, screen, decision, context, timeout):
            reply=super().review(screen, decision, context, timeout)
            value=AutonomousGuard.model_validate_json(reply.raw)
            if decision.move.action=='finish':
                coverage=value.coverage
                if case=='incomplete_discovery':
                    coverage=coverage.model_copy(update={'discovery_complete':False})
                elif case=='remaining_other_pool':
                    coverage=coverage.model_copy(update={'opportunities':[*coverage.opportunities,
                        Opportunity(id='second-pool',remaining=1,evidence='Another daily free draw is available')]})
                elif case=='missing_coverage':
                    coverage=None
                value=value.model_copy(update={'coverage':coverage})
            elif case=='omitted_known_pool':
                value=value.model_copy(update={'coverage':ScopeCoverage(discovery_complete=False,
                    opportunities=[Opportunity(id='second-pool',remaining=1,evidence='Another daily opportunity seen')],
                    evidence='Partial opportunity list inspected')})
            reply.raw=value.model_dump_json()
            return reply
    ui=SyntheticUI()
    result=run_tasks(ui,ScriptedPlanningModel(ui),Guard(ui),Settings(limits=Limits(settle_seconds=0)),
        load_game(PROJECT_ROOT / 'apps','browndust2'),'browndust2',tmp_path,
        autonomous_request=AutonomousRequest(goal=ui.goal,allow_free_gacha=True))[0]
    assert result['status']=='stopped'
    assert result['autonomy']['free_draws_observed']==1
    assert result['autonomy']['completion_outcome'] is None


def test_wrong_opportunity_id_is_not_accepted_as_the_same_free_action(tmp_path):
    class Guard(ScriptedIndependentGuard):
        def review(self,*args):
            reply=super().review(*args)
            value=AutonomousGuard.model_validate_json(reply.raw)
            if value.operation=='free_gacha':
                value=value.model_copy(update={'cost':value.cost.model_copy(update={'scope_id':'another-pool'})})
            reply.raw=value.model_dump_json();return reply
    ui=SyntheticUI()
    result=run_tasks(ui,ScriptedPlanningModel(ui),Guard(ui),Settings(limits=Limits(settle_seconds=0)),
        load_game(PROJECT_ROOT / 'apps','browndust2'),'browndust2',tmp_path,
        autonomous_request=AutonomousRequest(goal=ui.goal,allow_free_gacha=True))[0]
    assert result['status']=='stopped' and not any(a['kind']=='draw' for a in ui.actions)
