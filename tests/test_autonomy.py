import json
from pathlib import Path

import pytest
import yaml

from app_automation.apps.browndust2.autonomy import (AutonomousRequest,AutonomousDecision,AutonomousGuard,AutonomousSession,
                            AutonomousViolation,EffectAssessment)
from app_automation.composition import application_adapter
from app_automation.config import load_game
from core.settings import Settings,Limits
from examples.autonomous_ui import (SyntheticUI,ScriptedPlanningModel,ScriptedIndependentGuard,
                                    cost,no_effect)
from models.base import Reply
from runtime.policy import SafetyPolicy,SafetyViolation
from tasks.runner import run_tasks
from tasks.skills import prepare_tasks,PROJECT_ROOT


def run(tmp_path,scenario='success',*,size=(720,1000),allow=True,model_factory=None,guard_factory=None,**kwargs):
    ui=SyntheticUI(scenario,size=size,seed=87)
    model=(model_factory or ScriptedPlanningModel)(ui)
    guard=(guard_factory or ScriptedIndependentGuard)(ui)
    request=AutonomousRequest(goal=ui.goal,allow_free_gacha=allow and scenario!='other_goal')
    result=run_tasks(ui,model,guard,Settings(limits=Limits(settle_seconds=0,retry_delay_seconds=0)),
        load_game(PROJECT_ROOT/'apps','browndust2'),'browndust2',tmp_path,
        autonomous_request=request,**kwargs)[0]
    return result,ui,model,guard


@pytest.mark.parametrize('size',[(720,1000),(1100,650)])
@pytest.mark.parametrize('scenario',['success','already_done','recovery','other_goal','paid','tickets','unknown_cost','no_effect','unknown_input'])
def test_generic_runner_contract_across_uncompiled_tasks_and_layouts(tmp_path,scenario,size):
    result,ui,model,guard=run(tmp_path,scenario,size=size)
    expected='completed' if scenario in {'success','already_done','recovery','other_goal'} else 'stopped'
    assert result['status']==expected
    assert result['skill']['name']=='browndust2:autonomous_request'
    assert result['skill']['binding']['task_id']=='autonomous_request'
    assert 'workflow' not in result and model.calls and guard.calls
    assert all(c['_task_skill'].mode=='autonomous' for c in model.contexts)
    draws=[a for a in ui.actions if a['kind']=='draw']
    if scenario in {'paid','tickets','unknown_cost','already_done','other_goal'}:assert not draws
    elif scenario=='success':
        assert len(draws)==1 and result['autonomy']['free_draws_observed']==1
        assert result['autonomy']['completion_outcome']=='completed'
        assert {'discover','perform','verify'}<=result['autonomy']['verified_subgoals'].keys()
    elif scenario in {'no_effect','unknown_input'}:
        assert len(draws)==1 and result['autonomy']['free_draws_attempted']==1
        assert result['autonomy']['free_draws_observed']==0
        assert result['autonomy']['completion_outcome'] is None
    if scenario=='unknown_input':assert result['autonomy']['journal'][-1]['outcome']=='unknown'
    if scenario=='already_done':assert result['autonomy']['completion_outcome']=='already_done'
    if scenario=='recovery':
        assert [a['kind'] for a in ui.actions][:3]==['enter','menu','enter']
        assert result['autonomy']['journal'][0]['outcome']=='no_effect'
    events=[json.loads(s) for s in (Path(result['log_dir'])/'actions.jsonl').read_text().splitlines()]
    assert any(e['event']=='autonomous_contract' for e in events)
    assert any(e['event']=='autonomous_plan' for e in events)


def test_no_capability_grant_stops_before_a_free_draw(tmp_path):
    result,ui,_,_=run(tmp_path,allow=False)
    assert result['status']=='stopped' and not any(a['kind']=='draw' for a in ui.actions)


def test_dry_run_keeps_only_a_proposed_plan_and_never_consumes_attempts(tmp_path):
    result,ui,_,guard=run(tmp_path,dry_run=True,launch=True)
    assert result['status']=='dry_run' and not ui.actions and guard.calls==1
    assert result['autonomy']['plan'] and result['autonomy']['journal']==[]
    assert result['autonomy']['free_draws_attempted']==0 and not result['autonomy']['verified_subgoals']


def test_task_scope_is_independently_checked(tmp_path):
    class Outside(ScriptedIndependentGuard):
        def review(self,*args):
            reply=super().review(*args)
            value=AutonomousGuard.model_validate_json(reply.raw)
            reply.raw=value.model_copy(update={'within_goal':False}).model_dump_json()
            return reply
    result,ui,_,_=run(tmp_path,guard_factory=Outside)
    assert result['status']=='stopped' and not ui.actions


def test_guard_reclassifies_draw_disguised_as_navigation(tmp_path):
    class Disguised(ScriptedPlanningModel):
        def plan_task(self,*args):
            reply=super().plan_task(*args);turn=AutonomousDecision.model_validate_json(reply.raw)
            if turn.operation=='free_gacha':
                turn=turn.model_copy(update={'operation':'navigation','cost':cost(),'risks':[]})
            reply.raw=turn.model_dump_json();return reply
    result,ui,_,_=run(tmp_path,model_factory=Disguised)
    assert result['status']=='stopped' and not any(a['kind']=='draw' for a in ui.actions)
    assert 'classification' in result['reason']


def test_completion_requires_zero_remaining_even_when_guard_claims_complete(tmp_path):
    class Remaining(ScriptedIndependentGuard):
        def review(self,screen,decision,context,timeout):
            reply=super().review(screen,decision,context,timeout)
            if decision.move.action=='finish':
                value=AutonomousGuard.model_validate_json(reply.raw)
                reply.raw=value.model_copy(update={'remaining_free_draws':1}).model_dump_json()
            return reply
    result,_,_,_=run(tmp_path,guard_factory=Remaining)
    assert result['status']=='stopped' and result['autonomy']['completion_outcome'] is None


def test_planner_cannot_verify_its_own_action_effect(tmp_path):
    class Disagrees(ScriptedIndependentGuard):
        def review(self,screen,decision,context,timeout):
            reply=super().review(screen,decision,context,timeout);value=AutonomousGuard.model_validate_json(reply.raw)
            pending=context['autonomy']['pending_action']
            if pending and pending['claim']['requires_receipt'] and value.previous_effect.outcome=='observed':
                effect=value.previous_effect.model_copy(update={'outcome':'no_effect','subgoal_complete':False})
                reply.raw=value.model_copy(update={'previous_effect':effect}).model_dump_json()
            return reply
    result,ui,_,_=run(tmp_path,guard_factory=Disagrees)
    assert result['status']=='stopped' and [a['kind'] for a in ui.actions]==['enter','draw']
    assert result['autonomy']['free_draws_attempted']==1 and result['autonomy']['free_draws_observed']==0
    assert 'perform' not in result['autonomy']['verified_subgoals']


def test_goal_routes_explicitly_and_missing_binding_never_falls_back(tmp_path):
    import shutil
    root=tmp_path/'project'
    shutil.copytree(PROJECT_ROOT/'apps/browndust2/prompts',root/'apps/browndust2/prompts')
    game=load_game(PROJECT_ROOT/'apps','browndust2')
    request=AutonomousRequest(goal='一个从未配置过的新任务')
    selected=prepare_tasks(game,'browndust2',project_root=root,autonomous_request=request)
    assert selected[0][0].goal==request.goal and selected[0][1].mode=='autonomous'
    with pytest.raises(ValueError,match='exactly one'):
        prepare_tasks(game,'browndust2',request.goal,PROJECT_ROOT)
    (root/'apps/browndust2/prompts/autonomous.md').unlink()
    with pytest.raises(ValueError,match='Missing'):
        run_tasks(object(),object(),object(),Settings(),game,'browndust2',tmp_path/'never',
                  project_root=root,autonomous_request=request)
    assert not (tmp_path/'never').exists()


def test_autonomous_entry_does_not_require_a_legacy_mail_task():
    game=load_game(PROJECT_ROOT/'apps','browndust2').model_copy(update={'tasks':[]})
    request=AutonomousRequest(goal='发现并完成一个新的免费任务')
    selected=prepare_tasks(game,'browndust2',autonomous_request=request)
    assert len(selected)==1 and selected[0][0].id=='autonomous_request'
    with pytest.raises(ValueError,match='explicit'):prepare_tasks(game,'browndust2')


def test_cli_skill_inspection_does_not_touch_credentials_or_device(monkeypatch,capsys):
    from cli import main
    def forbidden(*args,**kwargs):raise AssertionError('No external initialization')
    for name in ['load_settings','load_dotenv','ADB','RemoteVisionModel']:monkeypatch.setattr(main,name,forbidden)
    assert main.main(['run','browndust2','--goal','帮我完成每日免费抽卡','--allow-free-gacha','--show-skill'])==0
    info=json.loads(capsys.readouterr().out)[0]
    assert info['autonomous_contract']['allow_free_gacha']
    assert info['workflow']['id'] == 'browndust2-free-draw-v1'


def first_turn(operation='free_gacha'):
    from cli.demo import make_decision
    from app_automation.apps.browndust2.autonomy import PlanProposal,Subgoal
    return AutonomousDecision(**make_decision().model_dump(),operation=operation,cost=cost(operation),
        plan=PlanProposal(subgoals=[Subgoal(id='act',goal='Perform the task',expected_evidence='Result visible')],
                          active_subgoal='act',revision_reason='Initial plan'),
        previous_effect=no_effect(),expected_effect='A visible result')


def guard_for(turn,**changes):
    from cli.demo import safe_guard
    return AutonomousGuard(**{**safe_guard(resource='free' if turn.operation in {'free_reward','free_gacha'} else 'none').model_dump(),**changes},
        within_goal=True,operation=turn.operation,cost=turn.cost,previous_effect=turn.previous_effect,coverage=None,remaining_free_draws=None)


def test_host_draw_budget_is_not_reset_by_plan_or_result():
    session=AutonomousSession(AutonomousRequest(goal='free draw',allow_free_gacha=True))
    turn=first_turn();session.propose(turn);session.before_dispatch(turn,'frame-1');session.dispatched()
    effect=EffectAssessment(action_id='action-1',outcome='observed',subgoal_complete=False,evidence='Result visible')
    next_turn=turn.model_copy(update={'previous_effect':effect})
    session.propose(next_turn);guard=guard_for(next_turn);session.check_guard(next_turn,guard)
    session.commit_review(next_turn,guard,'frame-2')
    with pytest.raises(AutonomousViolation,match='budget'):session.before_dispatch(next_turn,'frame-2')
    assert session.free_draws_attempted==session.free_draws_observed==1


def test_resource_count_disagreement_cannot_undercharge_host_quota():
    request=AutonomousRequest(goal='free draw',allow_free_gacha=True,max_free_draws=2)
    session=AutonomousSession(request);turn=first_turn();session.propose(turn)
    guard=guard_for(turn);guard=guard.model_copy(update={'cost':guard.cost.model_copy(update={'draw_count':2,'free_remaining':2})})
    with pytest.raises(AutonomousViolation,match='quantity'):session.check_guard(turn,guard)


@pytest.mark.parametrize('field,value',[('premium_currency',1),('tickets',1),('money_minor',1),('tickets',None),('free_remaining',None),('free_remaining',0)])
def test_zero_cost_fields_must_be_independently_explicit(field,value):
    from cli.demo import make_screen
    turn=first_turn();turn=turn.model_copy(update={'cost':turn.cost.model_copy(update={field:value})})
    policy=SafetyPolicy(adapter=application_adapter('browndust2',AutonomousRequest(goal='free draw',allow_free_gacha=True)))
    with pytest.raises(SafetyViolation):policy.validate(turn,make_screen(0))
    with pytest.raises(SafetyViolation):policy.validate_guard(guard_for(turn))


def test_legacy_policy_does_not_accept_autonomous_capabilities():
    from cli.demo import make_screen
    with pytest.raises(SafetyViolation):SafetyPolicy(adapter=application_adapter('browndust2')).validate(first_turn(),make_screen(0))


def test_non_applicable_cost_is_only_allowed_for_independently_classified_non_resource_action():
    from cli.demo import make_screen
    turn=first_turn('navigation')
    turn=turn.model_copy(update={'cost':turn.cost.model_copy(update={
        'premium_currency':None,'tickets':None,'money_minor':None})})
    policy=SafetyPolicy(adapter=application_adapter('browndust2',AutonomousRequest(goal='navigate')))
    policy.validate(turn,make_screen(0));policy.validate_guard(guard_for(turn))
    turn=turn.model_copy(update={'cost':turn.cost.model_copy(update={'tickets':1})})
    with pytest.raises(SafetyViolation):policy.validate(turn,make_screen(0))


def test_revising_subgoal_keeps_the_executed_action_snapshot():
    session=AutonomousSession(AutonomousRequest(goal='navigate'))
    turn=first_turn('navigation');session.propose(turn);session.before_dispatch(turn,'frame')
    changed=turn.plan.model_copy(update={'subgoals':[turn.plan.subgoals[0].model_copy(update={'goal':'Unrelated operation'})]})
    effect=EffectAssessment(action_id='action-1',outcome='no_effect',subgoal_complete=False,evidence='Current scene')
    original=session.journal[0]['subgoal'].copy()
    session.propose(turn.model_copy(update={'plan':changed,'previous_effect':effect}))
    assert session.journal[0]['subgoal']==original
    assert session.plan.subgoals[0].goal=='Unrelated operation'
    # This is only a proposal. The independent guard must still reject actions outside the user goal.
    rejected=guard_for(turn).model_copy(update={'within_goal':False})
    with pytest.raises(AutonomousViolation,match='scope'):
        session.compare_candidate(turn,rejected)


def test_plan_revision_budget_does_not_turn_into_completion():
    session=AutonomousSession(AutonomousRequest(goal='navigate',max_plan_revisions=1))
    turn=first_turn('navigation');session.propose(turn)
    replacement=turn.plan.model_copy(update={'subgoals':[turn.plan.subgoals[0].model_copy(update={'id':'another-route'})],
                                           'active_subgoal':'another-route'})
    with pytest.raises(AutonomousViolation,match='revision budget'):session.propose(turn.model_copy(update={'plan':replacement}))
    assert session.completion_outcome is None


@pytest.mark.parametrize('flip_capture',[2,3])
def test_free_target_becoming_paid_before_guard_or_dispatch_never_executes(tmp_path,flip_capture):
    class ChangedPrice(SyntheticUI):
        pool_captures=0
        def screenshot(self):
            if self.state=='pool':
                self.pool_captures+=1
                if self.pool_captures>=flip_capture:self.scenario='paid'
            return super().screenshot()
    ui=ChangedPrice()
    request=AutonomousRequest(goal=ui.goal,allow_free_gacha=True)
    result=run_tasks(ui,ScriptedPlanningModel(ui),ScriptedIndependentGuard(ui),
        Settings(limits=Limits(settle_seconds=0,max_replans=1)),
        load_game(PROJECT_ROOT/'apps','browndust2'),'browndust2',tmp_path,autonomous_request=request)[0]
    assert result['status']=='stopped' and not any(a['kind']=='draw' for a in ui.actions)
    assert result['autonomy']['free_draws_attempted']==0


def test_missing_goal_mode_or_overbroad_capability_binding_fails_before_device(tmp_path):
    import shutil
    root=tmp_path/'p'
    shutil.copytree(PROJECT_ROOT/'apps/browndust2/prompts',root/'apps/browndust2/prompts')
    game=load_game(PROJECT_ROOT/'apps','browndust2')
    game.autonomous.allowed_capabilities=[]
    with pytest.raises(ValueError,match='capability'):
        run_tasks(object(),object(),object(),Settings(),game,
            'browndust2',tmp_path/'never',project_root=root,
            autonomous_request=AutonomousRequest(goal='free draw',allow_free_gacha=True))
    assert not (tmp_path/'never').exists()


def test_progress_journal_outlives_six_turn_history_without_enlarging_permissions():
    session=AutonomousSession(AutonomousRequest(goal='navigate'))
    turn=first_turn('navigation')
    for i in range(20):
        if i:
            turn=turn.model_copy(update={'previous_effect':EffectAssessment(action_id=f'action-{i}',outcome='observed',
                                                                          subgoal_complete=False,evidence='Destination visible')})
        session.propose(turn);guard=guard_for(turn);session.check_guard(turn,guard)
        session.commit_review(turn,guard,f'frame-{i}');session.before_dispatch(turn,f'frame-{i}');session.dispatched()
    assert len(session.context()['journal'])==16 and len(session.result()['journal'])==20
    assert not session.context()['contract']['allow_free_gacha']


@pytest.mark.parametrize('progress',[True,False])
def test_same_coordinate_can_advance_new_pages_but_not_repeat_on_unchanged_page(tmp_path,progress):
    from examples.autonomous_ui import Control
    from core.schemas import TargetBounds
    from cli.demo import safe_guard
    class ChainUI(SyntheticUI):
        stage=0
        state='page-0'
        def __init__(self):
            super().__init__('other_goal');self.state='page-0';self.goal='完成这四步免费导航设置'
        def controls(self):
            return [Control('Goal complete' if self.stage==4 else f'Next step {self.stage}',
                TargetBounds(left=300,top=240,right=600,bottom=360),'enter')]
        def tap(self,x,y):
            self.actions.append({'kind':'next','point':[x,y]})
            if progress:self.stage+=1
            self.state=f'page-{self.stage}'
    ui=ChainUI()
    class Planner:
        def plan_task(self,screen,context,timeout):
            turn=first_turn('navigation');pending=context['autonomy']['pending_action']
            effect=EffectAssessment(action_id=pending['id'],outcome='observed' if progress else 'no_effect',
                subgoal_complete=False,evidence=f'Current page {ui.stage}') if pending else no_effect()
            changes={'previous_effect':effect,'target':ui.controls()[0].label}
            if ui.stage==4:changes.update(move={'action':'finish','args':{}},operation='none',completion_evidence='Goal complete')
            return Reply(AutonomousDecision.model_validate({**turn.model_dump(),**changes}).model_dump_json(),0,{})
    class Guard:
        def review(self,screen,decision,context,timeout):
            value=AutonomousGuard(**safe_guard(resource='none',completion_verified=ui.stage==4).model_dump(),
                within_goal=True,operation=decision.operation,cost=decision.cost,
                previous_effect=decision.previous_effect,coverage=None,remaining_free_draws=None)
            return Reply(value.model_dump_json(),0,{})
    result=run_tasks(ui,Planner(),Guard(),Settings(limits=Limits(settle_seconds=0)),
        load_game(PROJECT_ROOT/'apps','browndust2'),'browndust2',tmp_path,
        autonomous_request=AutonomousRequest(goal=ui.goal))[0]
    assert result['status']==('completed' if progress else 'stopped')
    assert len(ui.actions)==(4 if progress else 2)
