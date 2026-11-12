import json
from pathlib import Path
import threading
import time
from urllib.request import Request,urlopen
from urllib.error import HTTPError

import pytest

from dashboard.runs import RunRepository,RunNotFound
from dashboard.server import MonitorServer


def make_run(tmp_path):
    path=tmp_path/'2026-11-02'/'example'/'120000_goal_request_abcdef12'
    path.mkdir(parents=True)
    events=[dict(event='task_start',timestamp='2026-11-02T12:00:00+08:00',goal='Apply preference',task_id='goal_request'),
        dict(event='api_start',timestamp='2026-11-02T12:00:01+08:00',step=1,phase='planner'),
        dict(event='api_reply',timestamp='2026-11-02T12:00:02+08:00',step=1,phase='planner',raw='DO_NOT_EXPOSE_PROVIDER_RAW',reasoning_content='PRIVATE_REASONING'),
        dict(event='task_end',timestamp='2026-11-02T12:00:03+08:00',status='stopped',reason='Test complete',elapsed_seconds=3)]
    file=path/'actions.jsonl';file.write_text(''.join(json.dumps(v)+'\n' for v in events))
    return path,file


def test_snapshot_excludes_raw_provider_text_and_hidden_reasoning(tmp_path):
    path,file=make_run(tmp_path);repository=RunRepository(tmp_path)
    value=repository.snapshot(repository.list()[0]['id'])
    assert value['goal']=='Apply preference' and value['status']=='stopped' and value['stats']['api_calls']==1
    assert 'DO_NOT_EXPOSE' not in json.dumps(value) and 'PRIVATE_REASONING' not in json.dumps(value)
    with file.open('a') as f:f.write('{"event":"decision"')
    assert repository.snapshot(value['id'])['event_count']==4


def test_react_next_observation_updates_prior_input_without_a_fake_guard(tmp_path):
    path,file=make_run(tmp_path)
    with file.open('a') as out:
        for row in [dict(event='action_requested',step=1,action={'action':'tap','args':{'x':10,'y':10}},
                         autonomous_action={'id':'action-1'}),
                    dict(event='effect_observed',step=2,basis='planner_next_observation',
                         assessment={'action_id':'action-1','outcome':'no_effect','evidence':'Still on the same page','subgoal_complete':False})]:
            out.write(json.dumps(row)+'\n')
    repository=RunRepository(tmp_path)
    value=repository.snapshot(repository.list()[0]['id'])
    assert value['steps'][0]['effect']['outcome']=='no_effect'
    assert value['steps'][0]['guard'] is None


def test_hybrid_run_projects_only_public_workflow_and_source_fields(tmp_path):
    _, file = make_run(tmp_path)
    rows = [json.loads(line) for line in file.read_text().splitlines()]
    rows[0]['planning_mode'] = 'hybrid'
    rows[-1]['autonomy'] = dict(attempted={'pull': 1}, observed={'pull': 1}, journal=['private journal'])
    rows[1:1] = [
        dict(event='workflow_observation', step=1, node='open', observation='private observation'),
        dict(event='decision', step=1, proposal_source='workflow', decision={'reason': 'Open menu'}),
        dict(event='workflow_handoff', step=2, reason='Recover to home'),
        dict(event='decision', step=2, proposal_source='model', decision={'reason': 'Recover home'}),
    ]
    file.write_text(''.join(json.dumps(row)+'\n' for row in rows))
    repository = RunRepository(tmp_path)
    value = repository.snapshot(repository.list()[0]['id'])
    assert value['steps'][0]['proposal_source'] == 'workflow'
    assert value['steps'][0]['workflow_node'] == 'open'
    assert value['steps'][1]['proposal_source'] == 'model'
    assert value['progress']['observed'] == {'pull': 1}
    assert 'private observation' not in json.dumps(value) and 'private journal' not in json.dumps(value)


def test_repository_rejects_arbitrary_paths_and_symlinked_images(tmp_path):
    path,file=make_run(tmp_path);repository=RunRepository(tmp_path);id=repository.list()[0]['id']
    with pytest.raises(RunNotFound):repository.path('../.env')
    with pytest.raises(RunNotFound):repository.image(id,'../../.env')
    outside=tmp_path.parent/'private-test.txt';outside.write_text('private')
    (path/'step_001.png').symlink_to(outside)
    with pytest.raises(RunNotFound):repository.image(id,'step_001.png')


@pytest.fixture
def server(tmp_path):
    path,file=make_run(tmp_path/'logs');assets=tmp_path/'web';assets.mkdir();(assets/'index.html').write_text('<h1>Monitor</h1>')
    server=MonitorServer(('127.0.0.1',0),RunRepository(tmp_path/'logs'),assets)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    yield server,file
    server.stopping.set();server.shutdown();server.server_close();thread.join(timeout=2)


def test_http_is_read_only_and_rejects_other_origins(server):
    server,file=server;base=f'http://127.0.0.1:{server.server_port}'
    with urlopen(base+'/health',timeout=2) as r:assert json.load(r)['mode']=='read_only'
    with urlopen(base+'/api/runs',timeout=2) as r:assert len(json.load(r)['runs'])==1
    with pytest.raises(HTTPError) as exc:urlopen(Request(base+'/api/runs',data=b'{}'),timeout=2)
    assert exc.value.code==405
    with pytest.raises(HTTPError) as exc:urlopen(Request(base+'/api/runs',headers={'Origin':'https://untrusted.invalid'}),timeout=2)
    assert exc.value.code==403
    with pytest.raises(HTTPError) as exc:urlopen(base+'/%2e%2e/private-test.txt',timeout=2)
    assert exc.value.code==404


def test_two_sse_clients_receive_committed_changes_and_reconnect_without_raw_text(server):
    server,file=server;repository=server.repository;id=repository.list()[0]['id']
    base=f'http://127.0.0.1:{server.server_port}/api/runs/{id}/events'
    clients=[urlopen(base,timeout=3),urlopen(base,timeout=3)]
    def snapshot(client):
        while True:
            line=client.readline().decode()
            if line.startswith('data: '):return json.loads(line[6:])
    try:
        assert all(snapshot(c)['event_count']==4 for c in clients)
        with file.open('a') as out:out.write(json.dumps(dict(event='api_start',step=2,phase='locator',timestamp='2026-11-02T12:00:04+08:00'))+'\n')
        assert all(snapshot(c)['event_count']==5 for c in clients)
    finally:
        for c in clients:c.close()
    with urlopen(Request(base,headers={'Last-Event-ID':'4'}),timeout=3) as client:
        assert snapshot(client)['event_count']==5


def test_monitor_entry_does_not_load_credentials_or_device(monkeypatch,tmp_path):
    import main
    def forbidden(*args,**kwargs):raise AssertionError('No device, credentials or model initialization')
    for name in ('load_dotenv','load_settings','RemoteVisionModel','ADB'):monkeypatch.setattr(main,name,forbidden)
    monkeypatch.setattr('dashboard.server.serve',lambda *args,**kwargs:None)
    assert main.main(['--config',str(tmp_path/'missing.yaml'),'monitor'])==0
