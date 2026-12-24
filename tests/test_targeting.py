"""Intent/geometry boundaries and recovery, using explicit offline test doubles."""
from dataclasses import replace
import json

import httpx
import pytest

from core.contracts import GoalDecision,TaskContract
from core.planning import EffectContract
from core.targeting import TargetLocation,intent_schema,review_schema,location_to_pixels,location_schema
from examples.generic_goal import MemoryUI,MemoryObserver,ScriptedPlanner,ScriptedGuard,build_project
from models.base import Reply
from models.remote import RemoteVisionModel
from perception.text import TextResult,TextSpan
from perception.observation import FrameInfo
from perception.types import Box
from runtime.application import generic_adapter
from runtime.recovery import RecoveryLedger,RecoveryRequired
from runtime.targeting import unique_target,compare_target,corroborate_text,TargetingError
from core.settings import ModelSettings,Settings,Limits
from tasks.runner import run_tasks


def location(bounds,*,role='button',enabled=True,occluded=False):
    return TargetLocation.model_validate(dict(status='located',candidates=[dict(name='Apply',role=role,
        bounds=bounds,enabled=enabled,occluded=occluded,evidence='Complete visible control')],reason='Unique visible match'))


class SemanticPlanner(ScriptedPlanner):
    def plan_target(self,screen,context,timeout):
        self.observation=context['observation']
        data=json.loads(super().plan_task(screen,context,timeout).raw)
        data['target_bounds']=None
        if data['move']['action']=='tap':data['move']['args']={}
        return Reply(json.dumps(data),0,{})

    def locate_target(self,screen,query,action,timeout):
        observation=self.observation
        # Explicit synthetic scene facts, not a model accuracy result.
        item=observation['elements'][0]
        box={**item['bounds'],'right':item['bounds']['right']-1,'bottom':item['bounds']['bottom']-1}
        return Reply(location(box,role='text' if action=='finish' else 'button').model_dump_json(),0,{})


class GeometryGuard(ScriptedGuard):
    supports_target_review=True
    def review(self,screen,decision,context,timeout):
        actual=context['observation']['elements'][0]
        box={**actual['bounds'],'right':actual['bounds']['right']-1,'bottom':actual['bounds']['bottom']-1}
        independent=decision.model_copy(update={'target_bounds':__import__('core.schemas',fromlist=['TargetBounds']).TargetBounds(**box)})
        verdict=json.loads(super().review(screen,independent,context,timeout).raw)
        if not context.get('_targeting_required'):return Reply(json.dumps(verdict),0,{})
        return Reply(json.dumps(dict(verdict=verdict,target_location=location(box,
            role='text' if decision.move.action=='finish' else 'button').model_dump())),0,{})


def test_goal_uses_single_decision_even_when_model_exposes_old_locator_api(tmp_path):
    ui=MemoryUI(animate=False);planner=SemanticPlanner()
    result=run_tasks(ui,planner,GeometryGuard(),Settings(limits=Limits(settle_seconds=0)),build_project(tmp_path),
        'preferences',tmp_path/'logs',project_root=tmp_path,autonomous_request=TaskContract(goal='Apply preference'),observer=MemoryObserver(ui))[0]
    assert result['status']=='completed' and len(ui.actions)==1
    events=[json.loads(s) for s in (__import__('pathlib').Path(result['log_dir'])/'actions.jsonl').read_text().splitlines()]
    assert events[0]['planning_mode']=='react'
    assert not any(e['event'] in {'target_grounded','target_review','target_intent'} for e in events)
    assert [e['phase'] for e in events if e['event']=='api_start']==['planner','planner','guard']


def test_unused_legacy_locator_cannot_override_the_current_model_action(tmp_path):
    class Wrong(SemanticPlanner):
        def locate_target(self,*args):
            raise AssertionError('The ReAct loop must never call this legacy API')
    ui=MemoryUI(animate=False)
    result=run_tasks(ui,Wrong(),GeometryGuard(),Settings(limits=Limits(settle_seconds=0,max_replans=1)),
        build_project(tmp_path),'preferences',tmp_path/'logs',project_root=tmp_path,
        autonomous_request=TaskContract(goal='Apply preference'),observer=MemoryObserver(ui))[0]
    assert result['status']=='completed' and len(ui.actions)==1


@pytest.mark.parametrize('role,enabled,occluded',[('text',True,False),('button',None,False),('button',True,None),('icon',True,True)])
def test_unknown_or_text_only_target_cannot_become_an_input(role,enabled,occluded):
    screen=MemoryUI().screenshot()
    with pytest.raises(TargetingError):unique_target(location(dict(left=10,top=10,right=80,bottom=50),role=role,enabled=enabled,occluded=occluded),screen,action='tap')


def test_ocr_rejects_distant_candidate_without_claiming_a_text_box_is_a_control():
    screen=MemoryUI().screenshot()
    text=TextResult(frame=FrameInfo.from_screen(screen),producer='offline-fixture',elapsed_ms=0,
        spans=[TextSpan(text='Apply',score=.99,bounds=Box(left=100,top=100,right=150,bottom=125))])
    wrong=location(dict(left=10,top=100,right=60,bottom=140)).candidates[0]
    with pytest.raises(TargetingError,match='text anchor'):corroborate_text('Apply button',wrong,text)
    right=location(dict(left=90,top=90,right=165,bottom=140)).candidates[0]
    assert corroborate_text('Apply button',right,text)=='text_anchor_verified'


def test_dialog_title_in_query_is_not_the_control_text_anchor():
    screen=MemoryUI().screenshot()
    text=TextResult(frame=FrameInfo.from_screen(screen),producer='offline-fixture',elapsed_ms=0,
        spans=[TextSpan(text='Settings',score=1.0,bounds=Box(left=100,top=20,right=160,bottom=40)),
               TextSpan(text='Apply',score=1.0,bounds=Box(left=100,top=100,right=150,bottom=125))])
    target=location(dict(left=90,top=90,right=165,bottom=140)).candidates[0]
    assert corroborate_text('Apply button in the Settings dialog',target,text)=='text_anchor_verified'


def test_semantic_wire_has_no_tap_coordinates_and_preserves_current_effect_scope():
    binding=replace(generic_adapter(TaskContract(goal='Apply preference')).binding,effect_contract=EffectContract(None))
    ui=MemoryUI();screen=ui.screenshot();model=SemanticPlanner()
    data=json.loads(model.plan_target(screen,dict(observation=MemoryObserver(ui).observe(screen).model_dump(),
        autonomy=generic_adapter(TaskContract(goal='Apply preference')).session.context()),10).raw)
    binding.intent_response_schema.model_validate(data)
    data['move']['args']={'x':33,'y':945}
    with pytest.raises(ValueError):binding.intent_response_schema.model_validate(data)


def test_remote_reviewer_cannot_copy_candidate_geometry_or_rationale(monkeypatch):
    monkeypatch.setenv('TARGET_TEST_KEY','offline-key')
    ui=MemoryUI();screen=ui.screenshot();binding=replace(generic_adapter(TaskContract(goal='Apply preference')).binding,effect_contract=EffectContract(None))
    context=dict(_model_binding=binding,_targeting_required=True,autonomy=generic_adapter(TaskContract(goal='Apply preference')).session.context(),
                 observation=MemoryObserver(ui).observe(screen).model_dump())
    decision=GoalDecision.model_validate_json(ScriptedPlanner().plan_task(screen,context,10).raw)
    def handler(request):
        data=json.loads(request.content);candidate=json.loads(data['messages'][1]['content'][0]['text'])['candidate']
        assert candidate['move']['args']=={}
        assert not {'target_bounds','confidence','reason','observation'} & candidate.keys()
        assert 'target_location' in data['response_format']['json_schema']['schema']['properties']
        return httpx.Response(200,json={'choices':[{'message':{'content':'{}'},'finish_reason':'stop'}]})
    model=RemoteVisionModel(ModelSettings(name='test',api_key_env='TARGET_TEST_KEY'),httpx.Client(transport=httpx.MockTransport(handler)))
    try:model.review(screen,decision,context,10)
    finally:model.close()


def test_recovery_counts_jitter_and_does_not_change_resource_ledger():
    ledger=RecoveryLedger(2)
    journal=[]
    for i,y in enumerate((1798,1804)):
        journal.append(dict(id=f'action-{i}',outcome='no_effect',claim={'requires_receipt':False},
            move={'action':'tap','args':{'x':100,'y':y}},evidence='No expected destination'))
    ledger.settle(journal,3040,1904)
    class D:
        class M:
            action='tap'
            class A:x=102;y=1802
            args=A()
        move=M()
    with pytest.raises(RecoveryRequired):ledger.check(D(),3040,1904)
    ledger.settle(journal,3040,1904)
    assert len(ledger.failures)==2
    journal.append(dict(id='resource',outcome='no_effect',claim={'requires_receipt':True},move=D.move,evidence='Unknown'))
    ledger.settle(journal,3040,1904)
    assert len(ledger.failures)==2


def test_observed_ui_transition_allows_same_position_on_a_new_page():
    ledger=RecoveryLedger(1)
    ledger.settle([dict(id='a',outcome='no_effect',claim={'requires_receipt':False},move={'action':'tap','args':{'x':100,'y':100}})],500,500)
    ledger.settle([dict(id='b',outcome='unexpected',claim={'requires_receipt':False})],500,500)
    assert ledger.generation==1


@pytest.mark.parametrize('invalid_stage',[None,'tap','bounds'])
def test_remote_normalized_react_wire_completes_full_shared_loop(monkeypatch,tmp_path,invalid_stage):
    """Real gateway serialization/parsing with a local HTTP test transport, no remote model."""
    import base64
    from perception.screenshot import Screenshot
    monkeypatch.setenv('TARGET_LOOP_KEY','offline-key')
    ui=MemoryUI();seen=[];injected=[]
    def handler(request):
        payload=json.loads(request.content);content=payload['messages'][1]['content']
        context=json.loads(content[0]['text']);name=payload['response_format']['json_schema']['name'];seen.append(name)
        screen=Screenshot.from_png(base64.b64decode(content[-1]['image_url']['url'].split(',',1)[1]))
        observation=ui.frames[screen.fingerprint]
        from mobile.coordinates import convert_coordinates
        independent=GoalDecision.model_validate_json(ScriptedPlanner().plan_task(screen,context,10).raw)
        if 'candidate' not in context:
            value=convert_coordinates(independent,screen,to_pixels=False).model_dump()
            if invalid_stage and not injected:
                if invalid_stage=='tap':value['move']['args']['y']=2930
                else:value['target_bounds'].update(top=2780,bottom=2930)
                injected.append(True)
        else:
            assert name.startswith('GoalGuard_') and context['verification_phase']=='completion_evidence'
            value=json.loads(ScriptedGuard().review(screen,independent,context,10).raw)
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(value)},'finish_reason':'stop'}]})
    model=RemoteVisionModel(ModelSettings(name='offline-normalized',api_key_env='TARGET_LOOP_KEY',coordinate_space='normalized_1000'),
        httpx.Client(transport=httpx.MockTransport(handler)))
    try:
        result=run_tasks(ui,model,model,Settings(limits=Limits(settle_seconds=0)),build_project(tmp_path),
            'preferences',tmp_path/'logs',project_root=tmp_path,autonomous_request=TaskContract(goal='Apply preference'),observer=MemoryObserver(ui))[0]
    finally:model.close()
    assert result['status']=='completed' and len(ui.actions)==1
    assert all(not s.startswith(('LocatedReview_','TargetIntent_')) and not s.endswith('TargetLocation') for s in seen)
    assert len(seen)==3+int(invalid_stage is not None)
    assert result['replans']==int(invalid_stage is not None)
    assert bool(injected)==(invalid_stage is not None)


@pytest.mark.parametrize('field',['left','right','top','bottom'])
def test_normalized_target_wire_bounds_are_enforced_by_the_output_schema(field):
    value=location(dict(left=10,top=10,right=80,bottom=50)).model_dump()
    value['candidates'][0]['bounds'][field]=1001
    schema=location_schema('normalized_1000')
    with pytest.raises(ValueError):schema.model_validate(value)
    defs=schema.model_json_schema()['$defs']
    assert defs['NormalizedTargetBounds']['properties'][field]['maximum']==1000


@pytest.mark.parametrize('scenario',['success','no_effect'])
def test_semantic_resource_receipt_is_reviewed_before_the_next_input(tmp_path,scenario):
    from examples.autonomous_ui import SyntheticUI,ScriptedPlanningModel,ScriptedIndependentGuard
    from app_automation.apps.browndust2.autonomy import AutonomousRequest
    from app_automation.config import load_game
    from tasks.skills import PROJECT_ROOT
    ui=SyntheticUI(scenario)
    class Planner(ScriptedPlanningModel):
        def plan_target(self,*args):
            reply=super().plan_task(*args);data=json.loads(reply.raw);data['target_bounds']=None
            if data['move']['action']=='tap':data['move']['args']={}
            return Reply(json.dumps(data),0,{})
        def locate_target(self,screen,query,action,timeout):
            c=next(c for c in ui.frames[screen.fingerprint]['controls'] if c.label==query)
            return Reply(location(c.bounds.model_dump(),role='text' if action=='finish' else 'button').model_dump_json(),0,{})
    class Guard(ScriptedIndependentGuard):
        supports_target_review=True
        def review(self,screen,decision,context,timeout):
            reply=super().review(screen,decision,context,timeout)
            if not context.get('_targeting_required'):return reply
            c=next(c for c in ui.frames[screen.fingerprint]['controls'] if c.label==decision.target)
            return Reply(json.dumps(dict(verdict=json.loads(reply.raw),target_location=location(c.bounds.model_dump(),
                role='text' if decision.move.action=='finish' else 'button').model_dump())),0,{})
    result=run_tasks(ui,Planner(ui),Guard(ui),Settings(limits=Limits(settle_seconds=0)),
        load_game(PROJECT_ROOT / 'apps','browndust2'),'browndust2',tmp_path/'logs',project_root=PROJECT_ROOT,
        autonomous_request=AutonomousRequest(goal=ui.goal,allow_free_gacha=True))[0]
    assert sum(a['kind']=='draw' for a in ui.actions)==1
    assert result['autonomy']['free_draws_attempted']==1
    if scenario=='success':
        assert result['status']=='completed' and result['autonomy']['free_draws_observed']==1
    else:
        assert result['status']=='stopped' and result['autonomy']['pending_action'] is not None
        assert result['autonomy']['free_draws_observed']==0
