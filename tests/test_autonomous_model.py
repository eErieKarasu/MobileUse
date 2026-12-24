import json

import httpx
import pytest

from models.remote import RemoteVisionModel
from examples.autonomous_ui import SyntheticUI,ScriptedPlanningModel,ScriptedIndependentGuard
from app_automation.config import load_game
from mobile.coordinates import convert_coordinates
from core.settings import ModelSettings
from app_automation.apps.browndust2.autonomy import AutonomousDecision,AutonomousGuard,AutonomousRequest,AutonomousSession
from tasks.skills import prepare_tasks,PROJECT_ROOT


def test_autonomous_planner_and_guard_use_distinct_prompts_and_strict_schemas(monkeypatch):
    monkeypatch.setenv('AUTONOMY_TEST_KEY','test-only-no-real-key')
    ui=SyntheticUI();screen=ui.screenshot()
    request=AutonomousRequest(goal=ui.goal,allow_free_gacha=True)
    skill=prepare_tasks(load_game(PROJECT_ROOT / 'apps','browndust2'),'browndust2',autonomous_request=request)[0][1]
    from app_automation.apps.browndust2.profile import create_adapter
    context={'_model_binding':create_adapter(request).binding,'goal':ui.goal,'_task_skill':skill,'history':[{'untrusted':'planner history'}],
             'autonomy':AutonomousSession(request).context()}
    turn=AutonomousDecision.model_validate_json(ScriptedPlanningModel(ui).plan_task(screen,context,10).raw)
    guard=AutonomousGuard.model_validate_json(ScriptedIndependentGuard(ui).review(screen,turn,context,10).raw)
    schemas=[]
    def required_objects(value):
        if isinstance(value,dict):
            if value.get('type')=='object':
                assert value['additionalProperties'] is False
                assert set(value.get('required',[]))==set(value['properties'])
            for v in value.values():required_objects(v)
        elif isinstance(value,list):
            for v in value:required_objects(v)
    def handler(http_request):
        body=json.loads(http_request.content);wire=body['response_format']['json_schema'];schemas.append(wire['name'])
        assert wire['strict'];required_objects(wire['schema'])
        text=body['messages'][0]['content']
        assert skill.instructions in text
        assert '任何抽卡（包括免费抽）' not in text
        data=json.loads(body['messages'][1]['content'][0]['text'])
        assert data['autonomy']['contract']['goal']==request.goal
        if wire['name']=='AutonomousDecision':
            assert 'candidate' not in data
            value=turn
        else:
            assert 'history' not in data and 'candidate' in data
            assert '独立' in text and '真实 operation' in text
            value=guard
        return httpx.Response(200,json={'choices':[{'message':{'content':value.model_dump_json()},'finish_reason':'stop'}]})
    model=RemoteVisionModel(ModelSettings(name='test',api_key_env='AUTONOMY_TEST_KEY'),httpx.Client(transport=httpx.MockTransport(handler)))
    try:
        model.plan_task(screen,context,10)
        model.review(screen,turn,context,10)
    finally:model.close()
    assert schemas==['AutonomousDecision','AutonomousGuard']


def test_coordinate_conversion_preserves_plan_cost_and_effect_fields():
    ui=SyntheticUI();screen=ui.screenshot()
    context={'autonomy':AutonomousSession(AutonomousRequest(goal=ui.goal,allow_free_gacha=True)).context()}
    turn=AutonomousDecision.model_validate_json(ScriptedPlanningModel(ui).plan_task(screen,context,10).raw)
    normalized=convert_coordinates(turn,screen,to_pixels=False)
    converted=convert_coordinates(normalized,screen,to_pixels=True)
    assert isinstance(converted,AutonomousDecision)
    assert converted.plan==turn.plan and converted.cost==turn.cost and converted.previous_effect==turn.previous_effect


def test_synthetic_demo_never_loads_credentials_or_adb(monkeypatch,tmp_path):
    from cli import main
    def forbidden(*args,**kwargs):raise AssertionError('No external initialization')
    for name in ('load_settings','load_dotenv','RemoteVisionModel','ADB'):monkeypatch.setattr(main,name,forbidden)
    assert main.main(['--config',str(tmp_path/'missing.yaml'),'autonomy-demo','--logs-dir',str(tmp_path/'logs')])==0
