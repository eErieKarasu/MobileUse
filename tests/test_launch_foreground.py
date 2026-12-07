"""Reproduce a late launcher and foreground loss on passive vs actionable frames."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mobile.adb import DeviceError
from mobile.device import ForegroundMismatch
from runtime.launch import LaunchForeground
from runtime.runlog import RunLog
from test_browndust_batch_gacha import LifecycleUI, run


class LaunchUI(LifecycleUI):
    def __init__(self, scene, probes):
        super().__init__()
        self.initial_scene = scene
        self.probes = iter(probes)
        self.sole = False
        self.screens = 0

    def launch_app(self, package):
        self.inputs.append(('launch', package))
        self.phase = self.initial_scene

    def assert_foreground(self, package):
        response = next(self.probes, None)
        self.sole = response is None
        if response:
            raise response

    def screenshot(self):
        assert self.sole
        self.screens += 1
        return super().screenshot()

    def wait(self, seconds):
        pass


def test_foreground_recovers_before_first_frame_and_during_read_only_wait(tmp_path, monkeypatch):
    mismatch = ForegroundMismatch(['com.android.launcher'])
    ui = LaunchUI('loading', [mismatch, None, None, mismatch, None])
    result = run(tmp_path, monkeypatch, ui, launch=True, steps=1)
    assert result['reason'] == 'Maximum steps reached'
    assert [action for action, _ in ui.inputs] == ['launch'] and ui.screens == 2
    rows = (Path(result['log_dir']) / 'actions.jsonl').read_text().splitlines()
    probes = [row for line in rows if (row := json.loads(line))['event'] == 'launch_foreground']
    assert [(row['step'], row['phase']) for row in probes] == [
        (0, 'waiting'), (0, 'ready'), (1, 'waiting'), (1, 'ready')]
    assert probes[0]['observed_packages'] == ['com.android.launcher']


def test_unknown_startup_executes_five_doubling_waits_before_stopping(tmp_path, monkeypatch):
    ui = LaunchUI('unknown', [])
    waits = []
    ui.wait = waits.append
    result = run(tmp_path, monkeypatch, ui, launch=True, steps=8)
    assert waits == [1, 2, 4, 8, 16]
    assert result['status'] == 'stopped' and result['steps'] == 6
    assert result['last_screenshot'] == 'step_006.png'
    assert [action for action, _ in ui.inputs] == ['launch'] and result['executed_actions'] == 0
    assert not result['autonomy']['journal']


@pytest.mark.parametrize('fault', ['timeout', 'transport', 'before_input'])
def test_foreground_failure_cannot_issue_or_retry_input(tmp_path, monkeypatch, fault):
    mismatch = ForegroundMismatch(['com.android.launcher'])
    probes = {
        'timeout': [mismatch] * (LaunchForeground.max_waits + 1),
        'transport': [DeviceError('ADB device disconnected')],
        'before_input': [None, None, mismatch],  # Title candidate requires a strict verified frame.
    }
    ui = LaunchUI('title', probes[fault])
    result = run(tmp_path, monkeypatch, ui, launch=True, steps=1)
    assert result['status'] == 'stopped' and result['executed_actions'] == 0
    assert not result['autonomy']['journal'] and [action for action, _ in ui.inputs] == ['launch']
    assert ui.screens == (1 if fault == 'before_input' else 0)
    expected = {'timeout': 'wait exhausted', 'transport': 'disconnected', 'before_input': 'sole foreground'}
    assert expected[fault] in result['reason']


def test_foreground_poll_respects_remaining_task_time(tmp_path, monkeypatch):
    elapsed = []
    deadlines = []
    ui = LaunchUI('title', [ForegroundMismatch([])])
    ui.wait = elapsed.append
    ui.set_deadline = deadlines.append
    monkeypatch.setattr('runtime.launch.time', SimpleNamespace(monotonic=lambda: sum(elapsed)))
    log = RunLog(tmp_path, 'example', 'launch')
    foreground = LaunchForeground(ui, log, 'example.game', task_deadline=.25)
    with pytest.raises(DeviceError, match='wait exhausted'):
        foreground.observe(step=0)
    assert elapsed == [.25] and deadlines == [.25, .25]
    assert [json.loads(row)['phase'] for row in log.events_path.read_text().splitlines()] == ['waiting', 'timeout']
