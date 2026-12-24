import argparse
import hashlib
import importlib.util
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'src'))
spec = importlib.util.spec_from_file_location('mail_skill_step', PROJECT / 'scripts/mail_step.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
from app_automation.composition import application_adapter
from cli.demo import DemoRuntime, make_screen
from core.schemas import Decision
from core.settings import Limits
from mobile.actions import execute
from mobile.adb import DeviceError
from perception.screenshot import Screenshot
from runtime.policy import SafetyPolicy


def session(tmp_path, device=None):
    obj = mod.Session.__new__(mod.Session)
    obj.project = tmp_path
    obj.run = tmp_path / 'run'
    obj.run.mkdir()
    obj.Screen, obj.Decision, obj.execute = Screenshot, Decision, execute
    obj.device = device or DemoRuntime()
    obj.policy = SafetyPolicy(adapter=application_adapter('browndust2'))
    obj.settings = SimpleNamespace(limits=Limits())
    frame = obj.run / 'initial.png'
    frame.write_bytes(make_screen(0).png)
    obj.meta = {'created_epoch': time.time(), 'mode': 'codex_visual_supervision', 'inputs': 0,
                'claim_attempted': False, 'status': 'running', 'latest': {
                    'name': frame.name, 'created_epoch': time.time(), 'consumed': False,
                    'sha256': hashlib.sha256(frame.read_bytes()).hexdigest()}}
    obj.save()
    return obj, frame


def tap_args(frame):
    return argparse.Namespace(reference=frame, bounds=[400, 270, 500, 330], x=450, y=300,
                              note='Visible free mail claim button', intent='claim-all')


def test_one_input_new_observation_and_no_replay(tmp_path):
    obj, frame = session(tmp_path)
    result = obj.tap(tap_args(frame))
    assert len(obj.device.actions) == 1
    assert Path(result['screenshot']).is_file()
    assert result['screenshot'] != str(frame)
    with pytest.raises(ValueError, match='latest observation'):
        obj.tap(tap_args(frame))
    assert len(obj.device.actions) == 1


def test_expired_reference_never_taps(tmp_path):
    obj, frame = session(tmp_path)
    obj.meta['latest']['created_epoch'] -= 200
    with pytest.raises(ValueError, match='expired'):
        obj.tap(tap_args(frame))
    assert not obj.device.actions


def test_reference_tampering_never_taps(tmp_path):
    obj, frame = session(tmp_path)
    frame.write_bytes(make_screen(1).png)
    with pytest.raises(ValueError, match='changed on disk'):
        obj.tap(tap_args(frame))
    assert not obj.device.actions


def test_moved_target_never_taps(tmp_path):
    device = DemoRuntime()
    device.stage = 1
    obj, frame = session(tmp_path, device)
    with pytest.raises(ValueError, match='Target or orientation changed'):
        obj.tap(tap_args(frame))
    assert not device.actions


def test_unknown_outcome_is_consumed_and_logged(tmp_path):
    class Disconnected(DemoRuntime):
        def tap(self, x, y):
            self.actions.append(('attempt', x, y))
            raise DeviceError('disconnect')
    obj, frame = session(tmp_path, Disconnected())
    with pytest.raises(DeviceError):
        obj.tap(tap_args(frame))
    assert obj.meta['latest']['consumed']
    assert obj.meta['last_input_outcome'] == 'unknown'
    with pytest.raises(ValueError, match='already used'):
        obj.tap(tap_args(frame))
    events = [json.loads(x) for x in (obj.run / 'actions.jsonl').read_text().splitlines()]
    assert events[-1]['outcome'] == 'unknown'
    assert len(obj.device.actions) == 1


def test_claim_completion_requires_attempt(tmp_path):
    obj, frame = session(tmp_path)
    args = argparse.Namespace(reference=frame, outcome='claimed', evidence='Empty')
    with pytest.raises(ValueError, match='not attempted'):
        obj.finish(args)
    assert not (obj.run / 'result.json').exists()


def test_already_empty_is_recorded_without_claiming(tmp_path):
    obj, frame = session(tmp_path)
    result = obj.finish(argparse.Namespace(reference=frame, outcome='already-empty', evidence='Mailbox 0/100'))
    assert result['outcome'] == 'already-empty'
    assert result['unattended_agent_verified'] is False
    assert result['input_attempts'] == 0


def test_wrong_app_blocks_input(tmp_path):
    class OtherApp(DemoRuntime):
        def assert_foreground(self, package):
            raise DeviceError('wrong app')
    obj, frame = session(tmp_path, OtherApp())
    with pytest.raises(DeviceError):
        obj.tap(tap_args(frame))
    assert not obj.device.actions


def test_input_limit_blocks_before_dispatch(tmp_path):
    obj, frame = session(tmp_path)
    obj.meta['inputs'] = 12
    with pytest.raises(ValueError, match='input limit'):
        obj.tap(tap_args(frame))
    assert not obj.device.actions


def test_project_discovery_survives_checkout_move(tmp_path, monkeypatch):
    checkout = tmp_path / 'moved checkout'
    (checkout / 'src/mobile').mkdir(parents=True)
    (checkout / 'main.py').touch()
    (checkout / 'src/mobile/device.py').touch()
    script = checkout / 'scripts/mail_step.py'
    script.parent.mkdir(parents=True)
    script.touch()
    monkeypatch.chdir(tmp_path)
    assert mod.discover_project(script) == checkout
    assert mod.DEFAULT_PROJECT == PROJECT
