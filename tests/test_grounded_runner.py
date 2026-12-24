"""Synthetic integration: real runner/registry, scripted semantic and OCR evidence."""
import json
import shutil

import pytest
import yaml

from models.base import Reply
from perception.text import TextResult
from perception.observation import FrameInfo
from test_mail_workflow import mail_fixture,GuardOnly,ReplayRuntime


def test_registered_grounded_provider_keeps_independent_guard_and_exact_frame_binding(mail_fixture,tmp_path,monkeypatch):
    from core.settings import Settings,Limits,ModelSettings
    from app_automation.config import load_game
    from tasks.runner import run_tasks
    from perception.vision_observer import FactDraft,FactElement
    from perception.types import Box
    from perception.text import MacVisionTextBackend
    import models.remote

    root,_,screens=mail_fixture
    assets=root/'assets/grounded';assets.mkdir()
    shutil.copyfile(root/'assets/mail/open_mail.png',assets/'target.png')
    (assets/'detector.json').write_text(json.dumps({'templates':[{'id':'mail','label':'mail','image':'target.png','threshold':0.999}]}))
    (assets/'references.json').write_text(json.dumps({'version':1,'detector':'detector.json',
        'references':[{'id':'mail','role':'icon','names':['信封'],'bounds_kind':'complete_control'}]}))
    (assets/'worker').write_text('worker is mocked; never executed')
    (assets/'runtime.json').write_text(json.dumps({'ocr_worker':'assets/grounded/worker','references':'assets/grounded/references.json'}))
    app_config=root/'apps/browndust2/app.yaml'
    data=yaml.safe_load(app_config.read_text())
    data['tasks'][0]['workflow']={'id':'browndust2-mail-facts-v1','perception':{'id':'local-grounded-facts-v1',
        'resource':'assets/grounded/runtime.json'}}
    app_config.write_text(yaml.safe_dump(data,allow_unicode=True))
    draft=FactDraft(description='Scripted synthetic home',overlay_state='not_observed',uncertainties=[],
        elements=[FactElement(role='icon',name='信封',text=None,enabled=True,occluded=False,
                              bounds=Box(left=225,top=115,right=385,bottom=185))])
    class Model:
        def __init__(self,*args):pass
        def observe_facts(self,*args):return Reply(draft.model_dump_json(),0,{})
        def close(self):pass
    monkeypatch.setattr(models.remote,'RemoteVisionModel',Model)
    monkeypatch.setattr(MacVisionTextBackend,'recognize',lambda self,s,timeout:
        TextResult(frame=FrameInfo.from_screen(s),producer=self.fingerprint,spans=[],elapsed_ms=0))
    runtime=ReplayRuntime(screens,['home'])
    guard=GuardOnly(allow=False,risks=['purchase'])
    results=run_tasks(runtime,guard,guard,Settings(model=ModelSettings(name='test'),
        limits=Limits(settle_seconds=0,max_replans=0)),load_game(root/'apps','browndust2'),
        'browndust2',tmp_path/'run-logs',project_root=root,local_workflow=True)
    result=results[0]
    assert result['status']=='stopped' and guard.calls==1 and not runtime.actions
    assert result['observation_model']['remote']['calls']==1
    assert result['observation_model']['remote']['cache_hits']==1
    assert result['skill']['binding']['task_id']=='mail_reward'
    events=[json.loads(line) for line in ( __import__('pathlib').Path(result['log_dir'])/'actions.jsonl').read_text().splitlines()]
    observations=[e['observation'] for e in events if e['event']=='workflow_observation']
    assert observations and observations[0]['elements'][0]['bounds']=={'left':230,'top':120,'right':380,'bottom':180}
