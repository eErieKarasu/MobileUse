import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import permutations
from uuid import uuid4

import pytest

from cli import main
from app_automation import launcher
from app_automation.launcher import LaunchError, LaunchManager
from runtime.runlog import LAUNCH_ID_ENV, RunLog


def setup_manager(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("logs_dir: records\n")
    return LaunchManager(config, tmp_path / "records")


def batch():
    return dict(request_id=str(uuid4()), game_id="browndust2", task_id="autonomous_request",
                kind="batch", max_draws=8, launch=True)


def selected(*keys):
    return dict(request_id=str(uuid4()), game_id='browndust2', tasks=list(keys))


def replace_cli(monkeypatch, program, tmp_path):
    """The actual CLI and its Android/model dependencies never run."""
    original = subprocess.Popen
    calls = []
    def spawn(args, **kwargs):
        assert args[1].endswith("main.py") and kwargs.get("shell", False) is False
        calls.append(args)
        return original([sys.executable, "-c", program, str(tmp_path)], **kwargs)
    monkeypatch.setattr(launcher.subprocess, "Popen", spawn)
    return calls


def until(fn):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(.02)
    pytest.fail("Timed out waiting for the isolated test child")


def test_home_selection_is_bound_to_cli_and_stale_browser_launch_is_rejected(tmp_path, monkeypatch):
    config = tmp_path / 'config.yaml'
    config.write_text('logs_dir: records\n')
    manager = LaunchManager(config, tmp_path / 'records', resolve_device=lambda: 'selected-device')
    calls = replace_cli(monkeypatch, 'pass', tmp_path)
    payload = selected('start_game')
    with pytest.raises(LaunchError) as stale:
        manager.start({**payload, 'expected_serial': 'previous-device'})
    assert stale.value.status == 409
    assert not calls and manager.get(payload['request_id']) is None
    manager.start({**payload, 'expected_serial': 'selected-device'})
    assert main.parser().parse_args(calls[0][2:]).device_serial == 'selected-device'
    assert until(lambda: not manager.active())
    assert manager.activity_launches('selected-device')[0]['id'] == payload['request_id']
    assert manager.activity_launches('previous-device') == []
    with pytest.raises(LaunchError) as wrong_device_replay:
        manager.start({**payload, 'expected_serial': 'previous-device'})
    assert wrong_device_replay.value.status == 409 and len(calls) == 1


def test_exact_run_link_idempotency_and_cross_manager_lease(tmp_path, monkeypatch):
    manager = setup_manager(tmp_path)
    other = setup_manager(tmp_path)
    calls = replace_cli(monkeypatch, """
from pathlib import Path
import sys, time
from runtime.runlog import RunLog
root = Path(sys.argv[1])
log = RunLog(root / 'records', 'browndust2', 'autonomous_request')
log.event('task_start', task_id='autonomous_request', goal='抽取所有免费卡池')
end = time.monotonic() + 6
while not (root / 'release').exists() and time.monotonic() < end:
    time.sleep(.02)
log.event('task_end', status='completed')
""", tmp_path)
    payload = batch()
    try:
        started = manager.start(payload)
        assert started["id"] == payload["request_id"]
        assert calls == [[sys.executable, str(launcher.PROJECT_ROOT / "main.py"), "--config", str(manager.config),
                          "run", "browndust2", "--goal", "抽取所有免费卡池", "--allow-free-gacha",
                          "--max-free-draws", "8", "--local-workflow", "--launch"]]
        assert other.start(payload)["id"] == started["id"]
        with pytest.raises(LaunchError) as duplicate:
            other.start(batch())
        assert duplicate.value.status == 409
        with pytest.raises(LaunchError) as conflict:
            other.start({**payload, "max_draws": 1})
        assert conflict.value.status == 409
        unrelated = RunLog(manager.repository.root, "browndust2", "autonomous_request")
        unrelated.event("task_start", task_id="autonomous_request", goal="抽取所有免费卡池")
        unrelated.event("task_end", status="completed")
        run_id = until(lambda: other.get(started["id"])["run_id"])
        directory = manager.repository.path(run_id)
        assert directory != unrelated.path
        assert json.loads((directory / "actions.jsonl").read_text().splitlines()[0])["launch_id"] == payload["request_id"]
        assert other.get(started["id"])["status"] == "running"
    finally:
        (tmp_path / "release").touch()
    assert until(lambda: other.get(started["id"])["status"] == "finished")
    assert other.start(payload)["run_id"] == run_id
    assert len(calls) == 1


@pytest.mark.parametrize("changes", [
    {"game_id":"other"}, {"task_id":"mail_reward"}, {"kind":"history"}, {"kind":"task"},
    {"launch":1}, {"max_draws":True}, {"max_draws":0}, {"max_draws":11}, {"max_draws":1.5},
    {"goal":"untrusted journal text"}, {"command":"ignored"}, {"request_id":"../escape"},
])
def test_invalid_and_unbound_requests_never_spawn(tmp_path, monkeypatch, changes):
    manager = setup_manager(tmp_path)
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *a, **kw: pytest.fail("Unexpected launch"))
    with pytest.raises(LaunchError) as rejected:
        manager.start({**batch(), **changes})
    assert rejected.value.status == 400
    assert not manager.state.exists()
    assert manager.get("../escape") is None


def test_archive_root_and_external_running_task_block_launch(tmp_path, monkeypatch):
    manager = setup_manager(tmp_path)
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *a, **kw: pytest.fail("Unexpected launch"))
    archive = LaunchManager(manager.config, tmp_path / "archive")
    with pytest.raises(LaunchError) as foreign_root:
        archive.start(batch())
    assert foreign_root.value.status == 409 and not archive.state.exists()
    manual = RunLog(manager.repository.root, "browndust2", "mail_reward")
    manual.event("task_start", task_id="mail_reward")
    with pytest.raises(LaunchError) as running:
        manager.start(batch())
    assert running.value.status == 409


def test_early_cli_failure_has_safe_diagnostic_and_never_restarts(tmp_path, monkeypatch):
    manager = setup_manager(tmp_path)
    calls = replace_cli(monkeypatch,
        "import sys; print('private-stderr: Configured device is absent, offline, or unauthorized', "
        "file=sys.stderr); sys.exit(2)", tmp_path)
    exited, release = threading.Event(), threading.Event()
    reap = manager._reap
    def delayed_reap(process, request_id, fd):
        process.wait()
        exited.set()
        release.wait(5)
        reap(process, request_id, fd)
    monkeypatch.setattr(manager, "_reap", delayed_reap)
    payload = dict(request_id=str(uuid4()), game_id="browndust2", task_id="mail_reward", kind="task", launch=False)
    started = manager.start(payload)
    assert calls[0][-2:] == ["--task", "mail_reward"]
    try:
        assert exited.wait(3)
        assert manager.get(started["id"])["status"] == "starting"
    finally:
        release.set()
    until(lambda: manager.get(started["id"])["status"] == "failed")
    ended = manager.start(payload)
    assert ended["status"] == "failed" and ended["run_id"] is None
    assert "USB" in ended["message"] and "private-stderr" not in str(ended) and len(calls) == 1


@pytest.mark.parametrize("reuse_id", [False, True])
def test_simultaneous_requests_spawn_once(tmp_path, monkeypatch, reuse_id):
    first, second = setup_manager(tmp_path), setup_manager(tmp_path)
    calls = replace_cli(monkeypatch, """
from pathlib import Path
import time, sys
release = Path(sys.argv[1]) / 'release'
end = time.monotonic() + 5
while not release.exists() and time.monotonic() < end:
    time.sleep(.01)
""", tmp_path)
    original = launcher._arguments
    gate = threading.Barrier(2)
    def simultaneous_args(*args):
        result = original(*args)
        gate.wait(3)
        return result
    monkeypatch.setattr(launcher, "_arguments", simultaneous_args)
    left = batch()
    right = left if reuse_id else batch()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(first.start, left), pool.submit(second.start, right)]
        accepted = [f.result()["id"] for f in futures if not f.exception()]
        if reuse_id:
            assert accepted == [left["request_id"]] * 2
        else:
            assert len(accepted) == 1
            rejected = next(f.exception() for f in futures if f.exception())
            assert isinstance(rejected, LaunchError) and rejected.status == 409
        assert len(calls) == 1
    finally:
        (tmp_path / "release").touch()
    until(lambda: first.get(accepted[0])["status"] == "failed")


def test_exit_without_task_end_is_not_success(tmp_path, monkeypatch):
    manager = setup_manager(tmp_path)
    replace_cli(monkeypatch, """
from pathlib import Path
import sys
from runtime.runlog import RunLog
log = RunLog(Path(sys.argv[1]) / 'records', 'browndust2', 'autonomous_request')
log.event('task_start', task_id='autonomous_request')
""", tmp_path)
    started = manager.start(batch())
    until(lambda: manager.get(started["id"])["status"] == "failed")
    stale = manager.get(started["id"])["run_id"]
    assert manager.repository.snapshot(stale)["status"] == "running"
    retry = manager.start(batch())
    until(lambda: manager.get(retry["id"])["status"] == "failed")
    assert manager.get(retry["id"])["run_id"] != stale


def test_invalid_launch_marker_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv(LAUNCH_ID_ENV, "unrelated-environment-value")
    log = RunLog(tmp_path, "game", "task")
    log.event("task_start", task_id="task")
    assert "launch_id" not in json.loads(log.events_path.read_text())


@pytest.mark.parametrize('choices', [
    order for count in (1, 2, 3)
    for order in permutations(('start_game', 'mail_reward', 'daily_free_draw'), count)
], ids='-'.join)
def test_selected_tasks_resolve_in_requested_order(tmp_path, choices, monkeypatch, capsys):
    monkeypatch.setattr(main, 'ADB', lambda *args: pytest.fail('Skill inspection accessed a device'))
    command = launcher._arguments(launcher._validate(selected(*choices)), tmp_path / 'config.yaml')
    assert '--local-workflow' in command
    assert ('--launch' in command) == (choices[0] == 'start_game')
    assert main.main([*command[2:], '--show-skill']) == 0
    jobs = json.loads(capsys.readouterr().out)
    assert [job['task_id'] for job in jobs] == ['autonomous_request' if key == 'daily_free_draw' else key
                                               for key in choices]
    for key, job in zip(choices, jobs):
        contract = job['autonomous_contract']
        if key == 'daily_free_draw':
            assert contract['goal'] == '抽取所有免费卡池'
            assert contract['allow_free_gacha'] and contract['max_free_draws'] == 10
        else:
            assert contract is None


@pytest.mark.parametrize('changes', [
    {'tasks':[]}, {'tasks':['start_game','start_game']}, {'tasks':['unknown_task']},
    {'tasks':[{}]}, {'tasks':'start_game'}, {'tasks':['daily_free_draw'], 'max_draws':4},
    {'tasks':['start_game'], 'launch':True}, {'tasks':['start_game'], 'game_id':'other'},
])
def test_invalid_selection_cannot_spawn(tmp_path, monkeypatch, changes):
    manager = setup_manager(tmp_path)
    monkeypatch.setattr(launcher.subprocess, 'Popen', lambda *a, **kw: pytest.fail('Unexpected launch'))
    with pytest.raises(LaunchError) as rejected:
        manager.start({**selected('start_game'), **changes})
    assert rejected.value.status == 400 and not manager.state.exists()


def test_sequence_links_two_real_journals_without_relaunching_or_reusing_first_frame(tmp_path, monkeypatch):
    manager = setup_manager(tmp_path)
    calls = replace_cli(monkeypatch, """
from pathlib import Path
import sys, time
from runtime.runlog import RunLog
root = Path(sys.argv[1])
def wait_for(name):
    end = time.monotonic() + 8
    while not (root / name).exists() and time.monotonic() < end:
        time.sleep(.02)
for task in ['autonomous_request', 'start_game']:
    wait_for(task + '-begin')
    log = RunLog(root/'records', 'browndust2', task)
    log.event('task_start', task_id=task)
    wait_for(task + '-end')
    log.event('task_end', status='completed')
""", tmp_path)
    request = selected('daily_free_draw', 'start_game')
    def poll():
        return manager.get(request['request_id'])
    def statuses():
        return [task['status'] for task in poll()['tasks']]
    try:
        accepted = manager.start(request)
        assert accepted['run_id'] is None and statuses() == ['pending', 'pending']
        assert accepted['options']['tasks'] == request['tasks']
        assert [task['id'] for task in accepted['tasks']] == request['tasks']
        (tmp_path/'autonomous_request-begin').touch()
        first = until(lambda: poll()['run_id'])
        assert statuses() == ['running', 'pending']
        (tmp_path/'autonomous_request-end').touch()
        until(lambda: statuses() == ['completed', 'pending'])
        between = poll()
        assert between['status'] == 'starting' and between['run_id'] is None
        assert between['tasks'][0]['run_id'] == first
        (tmp_path/'start_game-begin').touch()
        second = until(lambda: poll()['run_id'])
        assert second != first and statuses() == ['completed', 'running']
    finally:
        for task in ('start_game', 'autonomous_request'):
            for phase in ('begin', 'end'):
                (tmp_path/f'{task}-{phase}').touch()
    until(lambda: poll()['status'] == 'finished')
    reopened = LaunchManager(manager.config, manager.repository.root)
    replay = reopened.start(request)
    assert replay['run_id'] == second and [t['run_id'] for t in replay['tasks']] == [first, second]
    with pytest.raises(LaunchError) as conflict:
        reopened.start({**request, 'tasks':list(reversed(request['tasks']))})
    assert conflict.value.status == 409
    assert len(calls) == 1


@pytest.mark.parametrize('first_status, expected', [('completed',['completed','failed']), ('stopped',['failed','skipped'])])
def test_exit_without_second_journal_never_completes_sequence(tmp_path, monkeypatch, first_status, expected):
    manager = setup_manager(tmp_path)
    calls = replace_cli(monkeypatch, f"""
from pathlib import Path
import sys
from runtime.runlog import RunLog
log = RunLog(Path(sys.argv[1])/'records', 'browndust2', 'start_game')
log.event('task_start', task_id='start_game')
log.event('task_end', status={first_status!r})
""", tmp_path)
    request = selected('start_game', 'daily_free_draw')
    manager.start(request)
    until(lambda: manager.get(request['request_id'])['status'] == 'failed')
    final = manager.get(request['request_id'])
    assert [t['status'] for t in final['tasks']] == expected
    assert final['tasks'][1]['run_id'] is None and len(calls) == 1
    if first_status == 'completed':
        assert final['run_id'] is None
