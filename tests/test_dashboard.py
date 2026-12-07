import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace
from urllib.request import Request,urlopen
from urllib.error import HTTPError

import pytest

from dashboard.runs import RunRepository,RunNotFound
from dashboard.batch_stages import batch_stages
from dashboard.launcher import LaunchError
from dashboard.server import MonitorServer, monitor_logs_root
from dashboard.catalog import task_bindings
from dashboard.device_status import DeviceStatusProbe
from mobile.adb import ADB, DeviceError
from runtime.runlog import RunLog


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


def test_old_input_return_and_unlinked_effect_cannot_verify_any_step(tmp_path):
    unlinked = dict(action_id=None, outcome='observed', evidence='A different screen')
    rows = [
        dict(event='action_result', step=1, action={'action':'back'}, success=True),
        dict(event='guard', step=2, verdict={'previous_effect':unlinked}),
        dict(event='effect_observed', step=3, assessment=unlinked),
        dict(event='action_result', step=4, success=False),
    ]
    steps = RunRepository(tmp_path).project('run', tmp_path, rows, 0)['steps']
    assert steps[0]['dispatch'] == {'id':None, 'action':{'action':'back'}, 'status':'runtime_returned'}
    assert steps[-1]['dispatch']['status'] == 'unknown'
    assert all(step['effect'] is None for step in steps)


def test_fixed_workflow_projects_verified_and_unrecognized_mail_transitions(tmp_path):
    def observation(step, node, target, scene, effect=None):
        return dict(event='workflow_observation', id='mail', step=step, node=node, planned_target=target,
                    observation=dict(scene_status='unknown' if scene == 'unknown' else 'known',
                                     scene_id=scene, frame={'fingerprint':str(step)}), effect=effect)

    def dispatch(step, node):
        return [dict(event='action_requested', step=step, workflow_node=node, autonomous_action=None),
                dict(event='action_result', step=step, success=True)]

    enter = dict(action='open_mail', before='home', after='mail_available',
                 status='transition_verified', screenshot_fingerprint='2')
    claim = dict(action='claim_all', before='mail_available', after='unknown',
                 status='unexpected', screenshot_fingerprint='3')
    rows = [dict(event='task_start', planning_mode='workflow'),
            observation(1, 'open-mail', 'open_mail', 'home'), *dispatch(1, 'open-mail'),
            observation(2, 'claim-mail', 'claim_all', 'mail_available', enter), *dispatch(2, 'claim-mail'),
            observation(3, None, '', 'unknown', claim)]
    repo = RunRepository(tmp_path)
    def effects(rows):
        return [step['effect'] for step in repo.project('run', tmp_path, rows, 0)['steps']]
    opened, attempted, stopped = effects(rows)
    assert opened['outcome'] == 'observed' and attempted['outcome'] == 'unexpected' and stopped is None
    for mismatch in ({'screenshot_fingerprint':'2'}, {'action':'open_mail'}, {'before':'home'}):
        altered = [*rows[:-1], {**rows[-1], 'effect':{**claim, **mismatch}}]
        assert effects(altered)[1] is None
    assert effects([*rows[:-2], rows[-1]])[1] is None  # No returned input.
    waiting = observation(3, None, '', 'unknown', {**claim, 'status':'no_effect'})
    confirmed = observation(4, 'finish', '', 'reward', {**claim, 'after':'reward',
                            'status':'transition_verified', 'screenshot_fingerprint':'4'})
    assert effects([*rows[:-1], waiting])[1]['outcome'] == 'no_effect'
    assert effects([*rows[:-1], waiting, confirmed])[1]['outcome'] == 'observed'


def test_animation_navigation_counts_as_input_and_keeps_receipt_on_draw(tmp_path):
    repo = RunRepository(tmp_path)
    tap = {'action': 'tap', 'args': {'x': 1780, 'y': 408}}
    decision = dict(move=tap, target='快进', reason='跳过当前抽卡动画')
    rows = [
        dict(event='action_requested', step=1, action=tap, autonomous_action={'id': 'draw'}),
        dict(event='action_result', step=1, success=True),
        dict(event='receipt_navigation_decision', step=2, decision=decision, resource_action_id='draw'),
        dict(event='receipt_navigation_requested', step=2, action=tap, resource_action_id='draw'),
    ]
    def project():
        return repo.project('run', tmp_path, rows, 0)

    requested = project()
    assert requested['stats']['executed_actions'] == 1
    assert requested['steps'][1]['decision'] == decision
    assert requested['steps'][1]['proposal_source'] == 'workflow'
    assert requested['steps'][1]['dispatch'] == dict(id=None, action=tap, status='requested')
    rows.append(dict(event='receipt_navigation_result', step=2, success=True, outcome='runtime_returned'))
    rows.append(dict(event='effect_observed', step=3, assessment=dict(action_id='draw', outcome='observed')))
    current = project()
    assert current['stats']['executed_actions'] == 2
    assert current['steps'][1]['dispatch']['status'] == 'runtime_returned'
    assert current['steps'][0]['effect']['action_id'] == 'draw' and current['steps'][1]['effect'] is None
    rows.append(dict(event='receipt_navigation_result', step=4, success=False, outcome='unknown'))
    assert project()['stats']['executed_actions'] == 2
    rows.append(dict(event='task_end', status='interrupted', executed_actions=2))
    assert project()['stats']['executed_actions'] == rows[-1]['executed_actions']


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


def test_startup_retakes_are_listed_served_and_linked_to_stop(tmp_path):
    path, file = make_run(tmp_path)
    start, *_, end = [json.loads(line) for line in file.read_text().splitlines()]
    frames = [
        'step_001.png', 'step_001_retry_1.png', 'step_001_review_retry_2.png',
        'step_001_verified.png', 'step_001_verified_retry_1.png',
    ]
    events = [
        start, dict(event='launch_requested'),
        dict(event='launch_foreground', step=0, phase='waiting', attempt=1, observed_packages=['desktop']),
        dict(event='launch_foreground', step=0, phase='ready', attempt=2, observed_packages=['game']),
    ]
    for name in frames:
        (path/name).write_bytes(name.encode())
        if name == 'step_001_retry_1.png':
            events.append(dict(event='workflow_observation_recheck', step=1, phase='observe', attempt=1))
        events.append(dict(event='screenshot', step=1, screenshot=name))
    events.extend([
        dict(event='workflow_observation_recheck', step=1, phase='_verified', attempt=1,
             status='observed', source_screenshot=frames[-2], screenshot=frames[-1], scene='unknown'),
        dict(event='workflow_observation', step=1,
             observation=dict(scene_id=None, diagnostics=['private text'])),
        dict(event='screenshot', step=1, screenshot='../step_001_retry_2.png'),
        dict(event='screenshot', step=1, screenshot={'invalid': 'name'}),
        dict(event='workflow_observation_recheck', step=2, phase='observe', attempt=1),
        {**end, 'reason':'No fixed workflow node matches', 'last_screenshot':frames[-1]},
    ])
    file.write_text(''.join(json.dumps(row)+'\n' for row in events))
    repo = RunRepository(tmp_path)
    run = repo.snapshot(repo.list()[0]['id'])
    assert [step['number'] for step in run['steps']] == [1, 2]
    assert run['steps'][0]['screenshots'] == frames
    assert run['steps'][1]['screenshots'] == []
    assert run['screenshot'] == frames[-1]
    for name in frames:
        assert repo.image(run['id'], name).read_bytes() == name.encode()
    timeline = run['events']
    assert [e['phase'] for e in timeline if e['event']=='launch_foreground'] == ['waiting','ready']
    old, observed, missing = [e for e in timeline if e['event']=='workflow_observation_recheck']
    assert (old['source_screenshot'], old['screenshot']) == tuple(frames[:2])
    assert observed['source_screenshot'] == frames[-2]
    assert 'source_screenshot' not in missing and 'screenshot' not in missing
    assert observed['screenshot'] == timeline[-1]['screenshot'] == frames[-1]
    assert timeline[-1]['reason'] == run['reason']
    assert 'private text' not in json.dumps(run)
    for name in ('../step_001_retry_2.png','step_001_retry_1.png/../actions.jsonl','step_001_retry_1.png.bak'):
        with pytest.raises(RunNotFound):
            repo.image(run['id'], name)
    (path/'step_001_retry_2.png').symlink_to(tmp_path/'outside.png')
    (tmp_path/'outside.png').write_bytes(b'outside')
    with pytest.raises(RunNotFound):
        repo.image(run['id'], 'step_001_retry_2.png')


def test_capture_times_and_latest_frame_follow_captures_not_later_references(tmp_path):
    repo = RunRepository(tmp_path)
    launch, step = 'step_000.png', 'step_001.png'
    rows = [
        dict(event='launch_foreground', step=0, screenshot=launch, phase='ready', timestamp='2026-01-01T12:00:00Z'),
        dict(event='screenshot', step=1, screenshot=step, timestamp='2026-01-01T12:00:02Z'),
        dict(event='decision', step=1, screenshot=step, decision={}, timestamp='2026-01-01T12:00:05Z'),
        dict(event='task_end', last_screenshot=launch, timestamp='2026-01-01T12:00:10Z'),
    ]
    snapshot = repo.project('run', tmp_path, rows, 0)
    assert snapshot['screenshot_times'] == {launch: rows[0]['timestamp'], step: rows[1]['timestamp']}
    assert snapshot['screenshot'] == step
    assert [s['number'] for s in snapshot['steps']] == [1]
    legacy = repo.project('run', tmp_path, rows[-1:], 0)
    assert legacy['screenshot'] == launch and legacy['screenshot_times'] == {}


def test_steps_keep_their_plan_target_through_plan_changes_and_fixed_actions(tmp_path):
    goals = [dict(id=key, goal=key, expected_evidence='Visible') for key in ('open', 'claim', 'return')]
    def plan(key):
        return dict(active_subgoal=key, subgoals=goals)
    rows = [
        dict(event='autonomous_plan', step=1, plan=plan('open')),
        dict(event='action_requested', step=1, action={'action':'tap'}, autonomous_action={'id':'action-1'}),
        dict(event='autonomous_progress', step=2, plan=plan('claim'), verified_subgoals={'open':{}}),
        dict(event='action_requested', step=2, action={'action':'tap'}, autonomous_action={'id':'action-2'}),
        dict(event='action_result', step=2, success=True, outcome='runtime_returned'),
        dict(event='action_requested', step=3, action={'action':'back'},
             autonomous_action={'id':'action-3','subgoal':{'id':'fixed-node'}}),
        dict(event='observation_wait', step=4, timestamp='2026-01-01T12:01:00Z'),
    ]
    snapshot = RunRepository(tmp_path).project('run', tmp_path, rows, 0)
    assert [s['subgoal_id'] for s in snapshot['steps']] == ['open', 'claim', 'fixed-node', None]
    assert [g['state'] for g in snapshot['subgoals']] == ['verified', 'active', 'pending']
    assert snapshot['steps'][1]['effect'] is None
    assert snapshot['steps'][3]['events'][-1]['event'] == 'observation_wait'


def test_polling_the_same_receipt_or_foreground_keeps_the_start_of_its_wait(tmp_path):
    rows = [
        dict(event='launch_foreground', step=0, phase=phase, timestamp=timestamp)
        for phase, timestamp in [('waiting', 't1'), ('waiting', 't2'), ('ready', 't3'), ('waiting', 't4')]
    ]
    rows.extend(dict(event='workflow_receipt_wait', step=i, action_id=action_id, timestamp=f't{i}')
                for i, action_id in [(5, 'input1'), (6, 'input1'), (7, 'input2')])
    events = RunRepository(tmp_path).project('run', tmp_path, rows, 0)['events']
    assert [event.get('wait_since') for event in events] == ['t1', 't1', None, 't4', 't5', 't5', 't7']


def test_batch_milestones_use_actual_category_evidence_and_match_legacy_receipts():
    category = {'key':'batch_category', 'attributes':{'category':'costume'}}
    workflow = dict(id='browndust2-free-draw-v1', node='open_batch', cleared_categories={},
                    observation={'scene_id':'gacha_batch_category', 'elements':[category]})
    obs = dict(event='workflow_observation', step=1, **workflow)
    rows = [obs, {**obs, 'step':2, 'node':'commit_batch'}, dict(event='action_requested', step=2, workflow_node='commit_batch', autonomous_action={'id':'a'}),
            dict(event='action_result', step=2, outcome='runtime_returned')]
    rows.append({**obs, 'step':3, 'cleared_categories':{'costume':'frame'}})
    assert batch_stages(rows)['stages']['gacha']['verified']
    assert not batch_stages(rows)['stages']['costume']['verified']
    rows.append(dict(event='effect_observed', step=3, assessment={'outcome':'observed','action_id':'different'}))
    assert not batch_stages(rows)['stages']['costume']['verified']
    rows.extend([dict(event='effect_observed', step=4, assessment={'outcome':'observed','action_id':'a'}),
                 {**obs, 'step':4, 'cleared_categories':{'costume':'frame'}}])
    assert batch_stages(rows)['stages']['costume']['verified']
    # A newly available entry invalidates a previously cleared category.
    assert not batch_stages([*rows, {**obs, 'step':5}])['stages']['costume']['verified']


def test_restored_batch_receipt_does_not_create_history_or_confirm_other_stages():
    snapshot = dict(id='browndust2-free-draw-v1', cleared_categories={'equipment':'frame'}, resumed=True,
                    submissions={'equipment':{'count':2,'action_id':'original','receipt':None}}, visits={'open_gacha':4})
    rows = [dict(event='batch_state_restored', pending_submission=True),
            dict(event='launch_preserved_receipt', step=0),
            dict(event='task_end', status='stopped', workflow=snapshot)]
    progress = batch_stages(rows)
    assert progress['active'] == 'equipment'
    assert not any(stage['verified'] for stage in progress['stages'].values())
    assert all(stage['step'] is None for stage in progress['stages'].values())
    assessment = {'outcome':'observed', 'action_id':'wrong-action'}
    snapshot['submissions']['equipment']['receipt'] = {'assessment':assessment}
    assert not batch_stages(rows)['stages']['equipment']['verified']
    assessment['action_id'] = 'original'
    assert batch_stages(rows)['stages']['equipment']['verified']
    assert '已有回执' in batch_stages(rows)['stages']['equipment']['detail']
    assert not batch_stages(rows)['stages']['costume']['verified']
    assert batch_stages([dict(event='workflow_observation', id=snapshot['id'], node='open_gacha')]) is None


def test_terminal_batch_summary_requires_terminal_evidence_not_a_finish_proposal():
    facts = dict(id='browndust2-free-draw-v1', node='finish',
                 cleared_categories={'costume':'a','equipment':'b'}, coverage_complete=True)
    rows = [dict(event='workflow_observation', step=3, **facts)]
    assert not batch_stages(rows)['stages']['summary']['verified']
    assert not batch_stages([*rows, dict(event='task_end',status='stopped',workflow=facts)])['stages']['summary']['verified']
    assert batch_stages([*rows, dict(event='task_end',status='completed',workflow=facts)])['stages']['summary']['verified']


def test_batch_history_uses_the_app_owning_the_run_directory(tmp_path):
    # Older journals have no app identity in their events.
    workflow = dict(id='browndust2-free-draw-v1', cleared_categories={'costume': 'frame'})
    for app in ('browndust2', 'example'):
        log = RunLog(tmp_path, app, 'autonomous_request')
        log.event('task_start', task_id='autonomous_request')
        log.event('task_end', status='stopped', workflow=workflow)
    repository = RunRepository(tmp_path)
    snapshots = {run['game']: repository.snapshot(run['id']) for run in repository.list()}
    assert snapshots['browndust2']['batch_progress']['stages']['costume']['verified']
    assert snapshots['example']['batch_progress'] is None


@pytest.fixture
def server(tmp_path):
    path,file=make_run(tmp_path/'logs');assets=tmp_path/'web';assets.mkdir();(assets/'index.html').write_text('<h1>Monitor</h1>')
    server=MonitorServer(('127.0.0.1',0),RunRepository(tmp_path/'logs'),assets,
                         device_probe=SimpleNamespace(get=lambda: {'status': 'connected', 'name': '我的_测试 手机'}))
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    yield server,file
    server.stopping.set();server.shutdown();server.server_close();thread.join(timeout=2)


@pytest.mark.parametrize(('serial', 'rows', 'status', 'target'), [
    (None, [], 'disconnected', None),
    (None, ['a offline'], 'disconnected', None),
    (None, ['a unauthorized'], 'unauthorized', None),
    (None, ['a recovery'], 'unknown', None),
    (None, ['a device', 'b offline'], 'multiple', None),
    (None, ['a device'], 'connected', 'a'),
    ('b', ['a device'], 'disconnected', None),
    ('b', ['a device', 'b unauthorized'], 'unauthorized', None),
    ('b', ['a device', 'b device'], 'connected', 'b'),
])
def test_device_status_tracks_configured_target(tmp_path, monkeypatch, serial, rows, status, target):
    config = tmp_path / 'config.yaml'
    config.write_text(json.dumps({'device': {'adb_path': 'test-adb', 'serial': serial}}))
    calls = []
    names = {'a': '我的_测试  手机', 'b': '备用机__二号'}
    enumerate_command = ['test-adb', 'devices']
    name_command = ['test-adb', '-s', target, 'shell', 'settings', 'get', 'global', 'device_name']

    def run(command, **kwargs):
        calls.append(command)
        assert kwargs['shell'] is False
        if command == enumerate_command:
            output = '\n'.join(['List of devices attached', *rows])
        else:
            assert target is not None and command == name_command
            output = names[target] + '\r\n'
        return subprocess.CompletedProcess(command, 0, output.encode(), b'')

    monkeypatch.setattr(subprocess, 'run', run)
    expected = {'status': status}
    if target:
        expected['name'] = names[target]
    assert DeviceStatusProbe(config).get() == expected
    assert calls == ([enumerate_command, name_command] if target else [enumerate_command])


@pytest.mark.parametrize('output', [
    b'', b'    \n', b'null\n', b'Error: permission denied\n',
    b'cmd: Can\'t find service: settings\n', b'java.lang.SecurityException: denied\n',
    b'first line\nsecond line\n', b'\xff', DeviceError('device disappeared'),
])
def test_device_status_keeps_connection_when_name_unavailable(tmp_path, monkeypatch, output):
    config = tmp_path / 'config.yaml'
    config.write_text('device: {}\n')

    def command(adb, *args, targeted=True):
        if args == ('devices',):
            assert not targeted
            return b'a device model:Name_Must_Not_Leak product:codename\n'
        assert targeted and adb.serial == 'a' and args == ('shell', 'settings', 'get', 'global', 'device_name')
        if isinstance(output, DeviceError):
            raise output
        return output

    monkeypatch.setattr(ADB, 'command', command)
    assert DeviceStatusProbe(config).get() == {'status': 'connected'}


def test_device_status_refreshes_after_failure_and_device_change(tmp_path, monkeypatch):
    config = tmp_path / 'config.yaml'
    config.write_text('device: {}\n')
    now = 0
    attempts = []

    def command(adb, *args, targeted=True):
        if args == ('devices',):
            attempts.append(now)
            if now == 0:
                raise DeviceError('device list timed out')
            return {5: b'a device\n', 10: b'b device\n', 15: b'b device\n', 20: b''}[now]
        assert targeted and args == ('shell', 'settings', 'get', 'global', 'device_name')
        assert adb.serial == ('a' if now == 5 else 'b')
        return {5: b'First Phone\n', 10: b'null\n', 15: b'Second Phone\n'}[now]

    monkeypatch.setattr(ADB, 'command', command)
    probe = DeviceStatusProbe(config, clock=lambda: now)
    assert probe.get() == {'status': 'unknown'}
    assert probe.get() == {'status': 'unknown'}
    assert attempts == [0]
    now = 5
    assert probe.get() == {'status': 'connected', 'name': 'First Phone'}
    now = 10
    assert probe.get() == {'status': 'connected'}
    now = 15
    assert probe.get() == {'status': 'connected', 'name': 'Second Phone'}
    now = 20
    assert probe.get() == {'status': 'disconnected'}
    assert attempts == [0, 5, 10, 15, 20]


def test_http_device_status_uses_read_only_probe(server):
    monitor, _ = server
    endpoint = f'http://127.0.0.1:{monitor.server_port}/api/device-status'
    with urlopen(endpoint, timeout=2) as response:
        assert response.status == 200
        assert json.load(response) == {'status': 'connected', 'name': '我的_测试 手机'}


def test_home_activity_http_returns_reviewable_history_without_claiming_legacy_device(server):
    monitor, _ = server
    route = f'http://127.0.0.1:{monitor.server_port}/api/home/activity'
    with urlopen(route, timeout=2) as response:
        feed = json.load(response)
    assert feed['active'] is None
    item, = feed['recent']
    assert (item['kind'], item['status'], item['detail']) == ('game', 'stopped', 'Test complete')
    assert item['href'] == f"#?app=example&run={item['id']}"
    with urlopen(route + '?serial=new-device', timeout=2) as response:
        assert json.load(response) == {'active': None, 'recent': []}
    with urlopen(route + '?serial=new-device&limit=3', timeout=2) as response:
        assert json.load(response) == {'active': None, 'recent': [], 'has_more': False}
    with pytest.raises(HTTPError) as exc:
        urlopen(route + '?limit=-5', timeout=2)
    assert exc.value.code == 400
    assert not monitor.launcher.db.exists()

    log = RunLog(monitor.repository.root, 'example', 'incomplete', serial='test-device')
    log.event('task_start', task_id='incomplete')
    with urlopen(route + '?serial=test-device', timeout=2) as response:
        unfinished, = json.load(response)['recent']
    run = f"http://127.0.0.1:{monitor.server_port}/api/runs/{unfinished['id']}"
    with urlopen(run + '?review=1', timeout=2) as response:
        review = json.load(response)
    assert review['status'] == unfinished['status'] == 'unconfirmed'
    assert review['reason'] == unfinished['detail']
    with urlopen(run + '/events?review=1', timeout=2) as response:
        snapshot = next(json.loads(line[6:]) for line in response if line.startswith(b'data: '))
    assert snapshot == review
    with urlopen(run, timeout=2) as response:
        assert json.load(response)['status'] == 'running'


def test_http_history_is_read_only_and_rejects_other_origins(server):
    server,file=server;base=f'http://127.0.0.1:{server.server_port}'
    with urlopen(base+'/health',timeout=2) as r:assert json.load(r)['mode']=='local_launcher'
    with urlopen(base+'/api/runs',timeout=2) as r:assert len(json.load(r)['runs'])==1
    with pytest.raises(HTTPError) as exc:urlopen(Request(base+'/api/runs',data=b'{}'),timeout=2)
    assert exc.value.code==405
    with pytest.raises(HTTPError) as exc:urlopen(Request(base+'/api/runs',headers={'Origin':'https://untrusted.invalid'}),timeout=2)
    assert exc.value.code==403
    with pytest.raises(HTTPError) as exc:urlopen(base+'/%2e%2e/private-test.txt',timeout=2)
    assert exc.value.code==404


def test_launch_http_only_accepts_bounded_same_origin_json(server):
    monitor, _ = server
    base = f'http://127.0.0.1:{monitor.server_port}'
    calls = []
    record = {'id':'5a24ef22-82bf-4c54-b0a9-78eae6a09a49', 'status':'starting', 'run_id':None, 'message':''}

    class FakeLauncher:
        def start(self, payload):
            if payload.get('request_id') == 'busy':
                raise LaunchError(409, '已有任务正在启动')
            calls.append(payload)
            return record

        def get(self, launch_id):
            return record if launch_id == record['id'] and calls else None

    monitor.launcher = FakeLauncher()
    endpoint = base + '/api/launches'
    payload = dict(request_id=record['id'], game_id='example', task_id='mail', kind='task', launch=False)
    data = json.dumps(payload).encode()
    headers = {'Origin':base, 'Content-Type':'application/json'}
    for extra, body, status in [
        ({'Content-Type':'application/json'}, data, 403),
        ({**headers, 'Origin':'null'}, data, 403),
        ({**headers, 'Origin':base.replace('127.0.0.1', 'localhost')}, data, 403),
        ({**headers, 'Host':'external.invalid'}, data, 403),
        ({**headers, 'Content-Type':'text/plain'}, data, 415),
        (headers, b'[]', 400),
        (headers, b'{', 400),
        (headers, b'x' * 4097, 413),
    ]:
        with pytest.raises(HTTPError) as exc:
            urlopen(Request(endpoint, data=body, headers=extra), timeout=2)
        assert exc.value.code == status
    for method in ('PUT', 'DELETE'):
        with pytest.raises(HTTPError) as exc:
            urlopen(Request(endpoint, method=method, data=data, headers=headers), timeout=2)
        assert exc.value.code == 405
    assert not calls
    with urlopen(Request(endpoint, data=data, headers=headers), timeout=2) as response:
        assert response.status == 202 and json.load(response) == record
        assert response.headers['Referrer-Policy'] == 'same-origin'
    with urlopen(endpoint + '/' + record['id'], timeout=2) as response:
        assert json.load(response) == record
    with pytest.raises(HTTPError) as exc:
        urlopen(endpoint + '/unknown', timeout=2)
    assert exc.value.code == 404 and calls == [payload]
    duplicate = json.dumps({**payload, 'request_id':'busy'}).encode()
    with pytest.raises(HTTPError) as exc:
        urlopen(Request(endpoint, data=duplicate, headers=headers), timeout=2)
    assert exc.value.code == 409 and json.load(exc.value)['error'] == '已有任务正在启动'


def test_monitor_log_directory_follows_config_and_explicit_archive(tmp_path):
    config = tmp_path/'config.yaml'
    config.write_text('logs_dir: records/current\n')
    assert monitor_logs_root(config, None) == tmp_path/'records/current'
    archive = tmp_path/'archive'
    assert monitor_logs_root(config, archive) == archive
    assert monitor_logs_root(tmp_path/'absent.yaml', None) == tmp_path/'logs'


def test_launch_store_errors_return_public_json(server):
    monitor, _ = server
    base = f'http://127.0.0.1:{monitor.server_port}'

    class UnavailableStore:
        def get(self, value):
            raise sqlite3.OperationalError('internal storage detail')

        start = get

    monitor.launcher = UnavailableStore()
    post = Request(base+'/api/launches', data=b'{}', headers={'Origin':base, 'Content-Type':'application/json'})
    for request in (post, base+'/api/launches/record'):
        with pytest.raises(HTTPError) as exc:
            urlopen(request, timeout=2)
        assert exc.value.code == 500
        error = json.load(exc.value)['error']
        assert error and 'internal storage detail' not in error


def test_catalog_reads_bound_game_goals_and_budget_without_exporting_instructions(tmp_path):
    import yaml
    root = Path(__file__).resolve().parents[1]
    game_config = Path('games/browndust2/config.yaml')
    (tmp_path / game_config.parent).mkdir(parents=True)
    shutil.copyfile(root / game_config, tmp_path / game_config)
    mail_pages = Path('games/browndust2/resources/detectors/mail-ui/pages.yaml')
    (tmp_path / mail_pages.parent).mkdir(parents=True)
    shutil.copyfile(root / mail_pages, tmp_path / mail_pages)
    game = yaml.safe_load((root / game_config).read_text())
    for skill in [game['autonomous']['skill'], *(task['skill'] for task in game['tasks'])]:
        folder = Path('skills') / skill
        (tmp_path / folder).mkdir(parents=True)
        for name in ('runtime.yaml', 'SKILL.md'):
            shutil.copyfile(root / folder / name, tmp_path / folder / name)
    manifest = tmp_path / 'skills/browndust2-autonomous/runtime.yaml'
    data = yaml.safe_load(manifest.read_text())
    data['workflow']['parameters']['batch_goals'] = ['新的免费批量目标']
    data['capability_limits'][0]['maximum'] = 7
    manifest.write_text(yaml.safe_dump(data))
    bindings = task_bindings(tmp_path)
    batch = next(binding for binding in bindings if binding['kind'] == 'batch')
    single = next(binding for binding in bindings if binding['kind'] == 'single')
    mail = next(binding for binding in bindings if binding['task_id'] == 'mail_reward')
    assert batch['goals'] == ['新的免费批量目标'] and batch['max_draws'] == 7
    assert single['goals'] == data['workflow']['parameters']['goals']
    assert mail['kind'] == 'task' and mail['task_id'] == 'mail_reward'
    assert batch['selection_id'] == 'daily_free_draw'
    assert mail['selection_id'] == 'mail_reward' and mail['title'] == '邮箱物品领取'
    assert 'selection_id' not in single
    assert 'instructions' not in batch and 'package' not in batch
    data['package'] = 'com.example.other'
    manifest.write_text(yaml.safe_dump(data))
    assert [binding['kind'] for binding in task_bindings(tmp_path)] == ['unavailable']


def test_catalog_and_catalog_events_share_task_bindings(server):
    monitor, _ = server
    base = f'http://127.0.0.1:{monitor.server_port}/api/runs'
    with urlopen(base, timeout=2) as response:
        catalog = json.load(response)
    with urlopen(f'http://127.0.0.1:{monitor.server_port}/api/apps', timeout=2) as response:
        assert json.load(response) == {'bindings': catalog['bindings']}
    assert [binding['selection_id'] for binding in catalog['bindings'] if binding['game_id'] == 'browndust2'] == [
        'start_game', 'mail_reward', 'daily_free_draw']
    assert all(binding['game_id'] != 'game_a' for binding in catalog['bindings'])
    with urlopen(base + '/events', timeout=2) as response:
        first_event = next(line[6:] for line in response if line.startswith(b'data: '))
    assert json.loads(first_event) == catalog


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
