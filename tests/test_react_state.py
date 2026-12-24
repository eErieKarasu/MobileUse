"""ReAct recovery, including the real trial's loading -> notice -> stale receipt sequence."""
from dataclasses import replace
import io
import json
from pathlib import Path

import httpx
from PIL import Image, ImageDraw
import pytest

from core.contracts import ActionClaim, CapabilityGrant, GoalDecision, GoalGuard, ResourceAmount, ResourceLimit, TaskContract
from core.planning import EffectAssessment, EffectContract, effect_bound_schema
from cli.demo import safe_guard
from examples.generic_goal import MemoryUI, MemoryObserver, ScriptedPlanner, ScriptedGuard, build_project
from models.base import Reply
from models.remote import RemoteVisionModel
from perception.observation import Evidence, FrameInfo, ScreenObservation, VisualElement
from perception.screenshot import Screenshot
from perception.types import Box
from runtime.application import generic_adapter
from runtime.session import SessionViolation, StateResyncRequired
from core.settings import Limits, ModelSettings, Settings
from tasks.runner import run_tasks


def effect(action_id=None, outcome='none', complete=False):
    return EffectAssessment(action_id=action_id, outcome=outcome, subgoal_complete=complete,
                            evidence='Current visible result' if action_id else '')


def turn_for(session):
    ui=MemoryUI(animate=False);screen=ui.screenshot()
    return GoalDecision.model_validate_json(ScriptedPlanner().plan_task(screen, {
        'observation':MemoryObserver(ui).observe(screen).model_dump(),'autonomy':session.context()},10).raw)


def guard_for(turn, assessment):
    return GoalGuard(**safe_guard(resource='none').model_dump(), within_goal=True, operation=turn.operation,
                     cost=turn.cost, previous_effect=assessment)


def resource_session():
    session=generic_adapter(TaskContract(goal='Use authorized operation',
        capabilities=[CapabilityGrant(capability='service',maximum=1)],
        resources=[ResourceLimit(resource='credits',maximum=2)])).session
    claim=ActionClaim(capability='service',units=1,resources=[ResourceAmount(resource='credits',amount=2)],
                      requires_receipt=True,evidence='Visible cost 2')
    turn=turn_for(session).model_copy(update={'cost':claim})
    session.propose(turn);session.before_dispatch(turn,'before');session.dispatched()
    return session,turn


@pytest.mark.parametrize('pending_id', [None,'action-2'])
@pytest.mark.parametrize('reported_id', ['action-1','nonexistent'])
def test_wire_effect_scope_rejects_settled_and_foreign_actions(pending_id,reported_id):
    session=generic_adapter(TaskContract(goal='Apply preference')).session
    turn=turn_for(session).model_copy(update={'previous_effect':effect(reported_id,'unexpected')})
    with pytest.raises(ValueError):
        effect_bound_schema(GoalDecision,pending_id).model_validate_json(turn.model_dump_json())


def test_no_pending_effect_allows_a_harmless_explanatory_note():
    session=generic_adapter(TaskContract(goal='Apply preference')).session
    turn=turn_for(session).model_copy(update={'previous_effect':effect().model_copy(update={'evidence':'No pending action'})})
    effect_bound_schema(GoalDecision,None).model_validate_json(turn.model_dump_json())


def test_workflow_uncertainty_cannot_be_encoded_as_an_arbitrary_hard_risk():
    session=generic_adapter(TaskContract(goal='Apply preference')).session
    binding=replace(generic_adapter(session.request).binding,effect_contract=EffectContract(None))
    turn=turn_for(session).model_copy(update={'risks':['The next page might differ; observe after clicking']})
    with pytest.raises(ValueError):binding.decision_response_schema.model_validate_json(turn.model_dump_json())
    # Known hard risk remains expressible and is still denied by execution policy.
    turn=turn.model_copy(update={'risks':['unknown']})
    binding.decision_response_schema.model_validate_json(turn.model_dump_json())
    from runtime.policy import SafetyPolicy, SafetyViolation
    with pytest.raises(SafetyViolation):
        SafetyPolicy(adapter=generic_adapter(session.request)).validate(turn,MemoryUI().screenshot())


class TransitionUI(MemoryUI):
    """The UI advances on observation during loading, without a planner/input trigger."""
    def __init__(self):
        super().__init__(animate=False)
        self.phase='settings';self.loading_captures=0

    def screenshot(self):
        if self.phase=='loading':
            self.loading_captures+=1
            if self.loading_captures>=2:self.phase='notice'
        self.captures+=1
        label={'settings':'Enter','loading':'Loading ...','notice':'Confirm notice','saved':'Saved'}[self.phase]
        image=Image.new('RGB',(720,1000),'#172635');draw=ImageDraw.Draw(image)
        box=Box(left=160,top=350,right=560,bottom=460)
        draw.rectangle((160,350,559,459),fill='#315a78');draw.text((180,390),label,fill='white')
        stream=io.BytesIO();image.save(stream,format='PNG');screen=Screenshot.from_png(stream.getvalue())
        e=Evidence(source='ui_tree',producer='synthetic-transition',frame_fingerprint=screen.fingerprint,region=box)
        target=VisualElement(id='current',key='current',bounds=box,name=label,text=label,
            role='text' if self.phase in {'loading','saved'} else 'button', enabled=True,occluded=False,evidence=[e])
        self.frames[screen.fingerprint]=ScreenObservation(frame=FrameInfo.from_screen(screen),observer_id='synthetic-ui-v1',
            scene_id=self.phase,scene_status='known',overlay_state='present' if self.phase=='notice' else 'not_observed',elements=[target])
        return screen

    def tap(self,x,y):
        self.actions.append(self.phase)
        self.phase={'settings':'loading','notice':'saved'}[self.phase]


class TransitionPlanner(ScriptedPlanner):
    def __init__(self,stale='once'):
        self.stale=stale;self.bad_sent=False;self.contexts=[]

    def plan_task(self,screen,context,timeout):
        self.contexts.append(context)
        reply=super().plan_task(screen,context,timeout);data=json.loads(reply.raw)
        phase=context['observation']['scene_id'];pending=context['autonomy']['pending_action']
        if phase=='loading':
            data.update(move={'action':'wait','args':{'seconds':0.01}},operation='observe',target_bounds=None)
        if pending:
            data['previous_effect']=effect(pending['id'],'unexpected' if phase in {'loading','notice'} else 'observed').model_dump()
        if phase=='notice' and not pending and (self.stale=='always' or (self.stale=='once' and not self.bad_sent)):
            data['previous_effect']=effect('action-1','unexpected').model_dump();self.bad_sent=True
        reply.raw=json.dumps(data);return reply


class TransitionGuard(ScriptedGuard):
    def review(self,screen,decision,context,timeout):
        reply=super().review(screen,decision,context,timeout);data=json.loads(reply.raw)
        observation=context['observation'];pending=context['autonomy']['pending_action']
        data.update(allow=True,screen_safe=True,target_safe=True,background_only_change=False,
                    operation='observe' if decision.move.action=='wait' else ('none' if decision.move.action=='finish' else 'navigation'))
        data['same_page']=observation['scene_id']!='notice' or decision.move.action!='wait'
        data['target_unchanged']=data['same_page']
        if pending:
            data['previous_effect']=effect(pending['id'], 'unexpected' if observation['scene_id']=='notice' else 'observed').model_dump()
        reply.raw=json.dumps(data);return reply


def transition_run(tmp_path,stale='once',max_replans=3):
    ui=TransitionUI();planner=TransitionPlanner(stale)
    result=run_tasks(ui,planner,TransitionGuard(),Settings(limits=Limits(settle_seconds=0,max_replans=max_replans)),
        build_project(tmp_path),'preferences',tmp_path/'logs',project_root=tmp_path,
        autonomous_request=TaskContract(goal='Enter and pass the harmless notice'),observer=MemoryObserver(ui))[0]
    events=[json.loads(s) for s in (Path(result['log_dir'])/'actions.jsonl').read_text().splitlines()]
    return result,ui,planner,events


def test_loading_notice_settlement_and_stale_report_recover_in_the_shared_loop(tmp_path):
    result,ui,planner,events=transition_run(tmp_path)
    assert result['status']=='completed' and ui.actions==['settings','notice']
    assert result['replans']==2
    assert sum(e['event']=='state_resync' for e in events)==1
    assert any(e['event']=='effect_observed' and e['basis']=='planner_next_observation' for e in events)
    synced=[c for c in planner.contexts if 'state_sync' in c]
    assert synced and synced[0]['effect_contract']['action_id'] is None
    assert synced[0]['autonomy']['journal'][0]['dispatch_status']=='runtime_returned'
    assert synced[0]['autonomy']['journal'][0]['outcome']=='unexpected'
    assert len(result['autonomy']['journal'])==2 and result['autonomy']['spent']=={}


def test_state_resync_is_bounded_and_never_replays_the_first_input(tmp_path):
    result,ui,planner,events=transition_run(tmp_path,stale='always',max_replans=2)
    assert result['status']=='stopped' and 'replan limit' in result['reason']
    assert ui.actions==['settings'] and result['autonomy']['pending_action'] is None
    failed=[c for c in planner.contexts if c['observation']['scene_id']=='notice']
    assert len({c['observation']['frame']['captured_at'] for c in failed})==len(failed)
    assert len(result['autonomy']['journal'])==1


def test_missing_initial_plan_requests_a_fresh_proposal_without_input(tmp_path):
    class Planner(ScriptedPlanner):
        first=True
        def plan_task(self,*args):
            reply=super().plan_task(*args)
            if self.first:
                self.first=False;data=json.loads(reply.raw);data['plan']=None;reply.raw=json.dumps(data)
            return reply
    ui=MemoryUI(animate=False);game=build_project(tmp_path)
    result=run_tasks(ui,Planner(),ScriptedGuard(),Settings(limits=Limits(settle_seconds=0)),game,'preferences',
        tmp_path/'logs',project_root=tmp_path,autonomous_request=TaskContract(goal='Apply preference'),
        observer=MemoryObserver(ui))[0]
    assert result['status']=='completed' and result['replans']==1 and len(ui.actions)==1


def test_stale_effect_never_erases_a_pending_resource_or_resets_its_budget():
    session,turn=resource_session();pending=json.loads(json.dumps(session.pending))
    bad=turn.model_copy(update={'previous_effect':effect('action-0','observed')})
    with pytest.raises(StateResyncRequired):session.propose(bad)
    assert session.pending==pending and session.spent=={'credits':2} and session.attempted=={'service':1}
    assert not session.observed
    with pytest.raises(SessionViolation):session.before_dispatch(turn,'new-frame')
    session.input_unknown()
    assert session.journal[0]['dispatch_status']=='unknown'
    with pytest.raises(SessionViolation):session.before_dispatch(turn,'later-frame')


@pytest.mark.parametrize('new_outcome',['observed','no_effect'])
def test_latest_independent_resource_observation_decides_receipt(new_outcome):
    session,turn=resource_session()
    proposed=effect('action-1','no_effect' if new_outcome=='observed' else 'observed')
    turn=turn.model_copy(update={'previous_effect':proposed})
    guard=guard_for(turn,effect('action-1',new_outcome))
    session.propose(turn);session.commit_review(turn,guard,'latest')
    assert session.journal[0]['dispatch_status']=='runtime_returned'
    if new_outcome=='observed':
        assert session.observed=={'service':1} and session.pending is None
    else:
        assert not session.observed and session.pending['id']=='action-1'
        with pytest.raises(StateResyncRequired):session.ensure_next_action(turn)
        with pytest.raises(SessionViolation):session.complete(guard,'latest')


def test_duplicate_resource_receipt_requests_sync_without_double_credit():
    session,turn=resource_session()
    turn=turn.model_copy(update={'previous_effect':effect('action-1','observed')})
    guard=guard_for(turn,turn.previous_effect)
    session.commit_review(turn,guard,'first-proof')
    before=session.result()
    with pytest.raises(StateResyncRequired):session.commit_review(turn,guard,'duplicate-proof')
    assert session.result()==before and session.observed=={'service':1}


def test_revisiting_a_goal_preserves_prior_evidence_and_consumed_budget():
    session,turn=resource_session()
    reviewed=turn.model_copy(update={'previous_effect':effect('action-1','observed',True)})
    session.commit_review(reviewed,guard_for(reviewed,reviewed.previous_effect),'observed')
    assert 'apply' in session.verified
    next_turn=turn.model_copy(update={'previous_effect':effect(),'cost':ActionClaim(
        capability=None,units=0,resources=[],requires_receipt=False,evidence='')})
    session.propose(next_turn);session.before_dispatch(next_turn,'revisited')
    assert not session.verified and len(session.subgoal_history)==1
    assert session.attempted=={'service':1} and session.spent=={'credits':2}
    with pytest.raises(SessionViolation):session.validate_claim(turn.cost)


def test_plan_interpretation_can_change_without_rewriting_input_facts_or_grants():
    session,turn=resource_session();original=json.loads(json.dumps(session.journal))
    revised=turn.plan.model_copy(update={'subgoals':[turn.plan.subgoals[0].model_copy(update={
        'goal':'Check the unexpected result before deciding what remains', 'expected_evidence':'Current result evidence'})]})
    turn=turn.model_copy(update={'plan':revised,'previous_effect':effect('action-1','unexpected')})
    session.propose(turn)
    assert session.journal==original and session.revisions==1
    assert session.spent=={'credits':2} and session.attempted=={'service':1}
    assert len(session.plan_history)==2 and session.request.goal=='Use authorized operation'
    with pytest.raises(SessionViolation):session.validate_claim(turn.cost)


def test_final_review_does_not_request_an_already_settled_effect_again(tmp_path):
    class Guard(ScriptedGuard):
        def review(self,screen,decision,context,timeout):
            if context.get('verification_phase')=='final_action_preconditions':
                assert context['effect_contract']['action_id'] is None
                assert context['autonomy']['pending_action'] is None
                assert decision.previous_effect.action_id is None
            return super().review(screen,decision,context,timeout)
    ui=MemoryUI();game=build_project(tmp_path)
    result=run_tasks(ui,ScriptedPlanner(),Guard(),Settings(limits=Limits(settle_seconds=0)),game,'preferences',
        tmp_path/'logs',project_root=tmp_path,autonomous_request=TaskContract(goal='Apply preference'),observer=MemoryObserver(ui))[0]
    assert result['status']=='completed' and len(ui.actions)==1


def test_unexpected_transitions_at_the_same_coordinates_are_not_a_false_click_loop(tmp_path):
    class Pages(TransitionUI):
        stage=0
        def screenshot(self):
            self.phase='saved' if self.stage==4 else 'settings'
            screen=super().screenshot()
            # Current semantic page facts change even though the control occupies one location.
            self.frames[screen.fingerprint]=self.frames[screen.fingerprint].model_copy(update={
                'scene_id':'saved' if self.stage==4 else f'page-{self.stage}'})
            return screen
        def tap(self,x,y):
            self.actions.append((x,y));self.stage+=1
    class Planner(ScriptedPlanner):
        def plan_task(self,screen,context,timeout):
            reply=super().plan_task(screen,context,timeout);data=json.loads(reply.raw)
            pending=context['autonomy']['pending_action']
            if pending:data['previous_effect']=effect(pending['id'],'unexpected').model_dump()
            reply.raw=json.dumps(data);return reply
    ui=Pages();game=build_project(tmp_path)
    result=run_tasks(ui,Planner(),ScriptedGuard(),Settings(limits=Limits(settle_seconds=0)),game,'preferences',
        tmp_path/'logs',project_root=tmp_path,autonomous_request=TaskContract(goal='Complete the visible pages'),
        observer=MemoryObserver(ui))[0]
    assert result['status']=='completed' and len(ui.actions)==4
    assert result['autonomy']['completion_outcome']=='completed'
    assert all(r['outcome']=='unexpected' for r in result['autonomy']['journal'])


@pytest.mark.parametrize('format',['json_schema','json_object'])
@pytest.mark.parametrize('pending_id',[None,'action-9'])
def test_model_wire_uses_the_same_host_effect_constraint_as_the_parser(monkeypatch,format,pending_id):
    monkeypatch.setenv('REACT_SCHEMA_KEY','offline-test-key')
    session=generic_adapter(TaskContract(goal='Apply preference')).session
    turn=turn_for(session).model_copy(update={'previous_effect':effect(pending_id,'no_effect') if pending_id else effect()})
    guard=guard_for(turn,turn.previous_effect)
    binding=replace(generic_adapter(session.request).binding,effect_contract=EffectContract(pending_id))
    seen=[]
    def handler(request):
        payload=json.loads(request.content)
        if format=='json_schema':schema=payload['response_format']['json_schema']['schema']
        else:schema=json.loads(payload['messages'][0]['content'].split('Required JSON schema: ',1)[1])
        ref=schema['properties']['previous_effect']['$ref'].split('/')[-1]
        assert schema['$defs'][ref]['properties']['action_id']['const']==pending_id
        data=json.loads(payload['messages'][1]['content'][0]['text'])
        assert '_model_binding' not in data
        seen.append(schema['title'])
        value=guard if 'candidate' in data else turn
        return httpx.Response(200,json={'choices':[{'message':{'content':value.model_dump_json()},'finish_reason':'stop'}]})
    model=RemoteVisionModel(ModelSettings(name='test',api_key_env='REACT_SCHEMA_KEY',response_format=format),
        httpx.Client(transport=httpx.MockTransport(handler)))
    ui=MemoryUI();screen=ui.screenshot();context={'_model_binding':binding,'effect_contract':EffectContract(pending_id).context()}
    try:
        model.plan_task(screen,context,10);model.review(screen,turn,context,10)
    finally:model.close()
    assert len(seen)==2 and all('_Effect_' in name for name in seen)


def test_low_confidence_candidate_is_replanned_not_executed(tmp_path):
    class Planner(ScriptedPlanner):
        first=True
        def plan_task(self,screen,context,timeout):
            reply=super().plan_task(screen,context,timeout)
            if self.first:
                self.first=False;data=json.loads(reply.raw);data['confidence']=0.5;reply.raw=json.dumps(data)
            elif 'candidate_feedback' in context:
                assert context['autonomy']['journal']==[]
            return reply
    ui=MemoryUI(animate=False);game=build_project(tmp_path)
    result=run_tasks(ui,Planner(),ScriptedGuard(),Settings(limits=Limits(settle_seconds=0)),game,'preferences',
        tmp_path/'logs',project_root=tmp_path,autonomous_request=TaskContract(goal='Apply preference'),
        observer=MemoryObserver(ui))[0]
    assert result['status']=='completed' and result['replans']==1 and len(ui.actions)==1


def test_low_confidence_replans_are_bounded_without_resource_inputs(tmp_path):
    class Planner(ScriptedPlanner):
        def plan_task(self,*args):
            reply=super().plan_task(*args);data=json.loads(reply.raw);data['confidence']=0.5;reply.raw=json.dumps(data);return reply
    ui=MemoryUI(animate=False);game=build_project(tmp_path)
    result=run_tasks(ui,Planner(),ScriptedGuard(),Settings(limits=Limits(settle_seconds=0,max_replans=1)),game,'preferences',
        tmp_path/'logs',project_root=tmp_path,autonomous_request=TaskContract(goal='Apply preference'),observer=MemoryObserver(ui))[0]
    assert result['status']=='stopped' and not ui.actions and not result['autonomy']['journal']
