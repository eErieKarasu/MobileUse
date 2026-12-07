"""Durable input boundaries and recovery, entirely against a synthetic local UI."""
from copy import deepcopy
import json

import pytest

from core.contracts import ActionClaim, CapabilityGrant, GoalDecision, ResourceAmount, ResourceLimit, TaskContract
from core.planning import EffectAssessment, Subgoal
from examples.generic_goal import MemoryObserver, MemoryUI, PACKAGE, build_project
from runtime.application import generic_adapter
from runtime.checkpoint import CheckpointError, DurableState
from runtime.session import GoalSession, SessionViolation
from settings import Limits, Settings
from tasks.graph import GraphWorkflow, Node
from tasks.registry import RuntimeRegistry
from tasks.runner import run_tasks


def resource_session():
    session = generic_adapter(TaskContract(goal='Free local operation',
        capabilities=[CapabilityGrant(capability='draw', maximum=2)],
        resources=[ResourceLimit(resource='credits', maximum=0)])).session
    turn = GoalDecision(move={'action': 'tap', 'args': {'x': 10, 'y': 10}}, reason='Free confirmation',
        observation='free confirmation', target='Confirm', target_bounds={'left': 0, 'top': 0, 'right': 20, 'bottom': 20},
        confidence=1.0, risks=[], completion_evidence='', plan=None,
        previous_effect=EffectAssessment(action_id=None, outcome='none', subgoal_complete=False, evidence=''),
        expected_effect='Result visible', operation='draw', cost=ActionClaim(capability='draw', units=2,
            resources=[ResourceAmount(resource='credits', amount=0)], requires_receipt=True, evidence='Free 2 draws'))
    session.before_dispatch(turn, 'before', fixed_subgoal=Subgoal(id='draw', goal='Free draw', expected_evidence='Result visible'))
    return session


def test_full_ledger_restores_and_unknown_dispatch_requires_explicit_recovery_receipt():
    original = resource_session()
    original.input_unknown()
    restored = GoalSession(original.request, original.rules)
    restored.restore(json.loads(json.dumps(original.snapshot())))
    effect = EffectAssessment(action_id='action-1', outcome='observed', subgoal_complete=False, evidence='Visible result and unchanged balance')
    with pytest.raises(SessionViolation):
        restored.commit_workflow_receipt(effect, 'result')
    restored.commit_workflow_receipt(effect, 'result', recovered=True)
    assert restored.pending is None and restored.attempted == restored.observed == {'draw': 2}
    assert restored.journal[0]['dispatch_status'] == 'unknown'
    assert restored.journal[0]['effect_observations'][-1]['basis'] == 'local_workflow_recovered_receipt'
    final = GoalSession(original.request, original.rules)
    final.restore(restored.snapshot())
    assert final.snapshot() == restored.snapshot()


@pytest.mark.parametrize('fault', ['contract', 'attempted', 'pending', 'receipt', 'dispatch'])
def test_incoherent_or_foreign_state_never_mutates_a_fresh_session(fault):
    original = resource_session()
    snapshot = deepcopy(original.snapshot())
    if fault == 'contract':
        snapshot['contract_sha256'] = 'foreign'
    elif fault == 'attempted':
        snapshot['state']['attempted'] = {}
    elif fault == 'pending':
        snapshot['state']['pending'] = None
    elif fault == 'receipt':
        snapshot['state']['journal'][0]['outcome'] = 'observed'
        snapshot['state']['observed'] = {'draw': 2}
        snapshot['state']['pending'] = None
    else:
        snapshot['state']['pending']['dispatch_status'] = 'runtime_returned'
    fresh = GoalSession(original.request, original.rules)
    before = fresh.snapshot()
    with pytest.raises(SessionViolation):
        fresh.restore(snapshot)
    assert fresh.snapshot() == before


def test_file_lock_atomic_replace_and_unreadable_state_preservation(tmp_path, monkeypatch):
    path = tmp_path / 'state.json'
    with DurableState(path) as state:
        assert state.load() is None
        state.save({'pending': 'input-1'})
        with pytest.raises(CheckpointError, match='locked'):
            DurableState(path)
        def failed_replace(*args):
            raise OSError('Synthetic disk error')
        monkeypatch.setattr('runtime.checkpoint.os.replace', failed_replace)
        with pytest.raises(CheckpointError):
            state.save({'pending': None})
        assert json.loads(path.read_text()) == {'pending': 'input-1'}
    path.write_text('invalid state')
    with DurableState(path) as state:
        with pytest.raises(CheckpointError):
            state.load()
        with pytest.raises(CheckpointError):
            state.save({})
    assert path.read_text() == 'invalid state'


def run_checkpoint_ui(tmp_path, *, fail_write=False, interrupt=False, fail_bind=False):
    ui = MemoryUI(animate=False)
    events = []
    if interrupt:
        def interrupted_tap(x, y):
            ui.actions.append((x, y))
            raise KeyboardInterrupt
        ui.tap = interrupted_tap
    def launch(package):
        assert events == ['bind']
        events.append('launch')
    ui.launch_app = launch
    class LocalWorkflow(GraphWorkflow):
        id = 'durable-example'
        local_verification = True
        def __init__(self, observer, parameters):
            super().__init__(observer, (
                Node('apply', 'settings', 'tap', 'Apply setting', target='current', next=('finish',)),
                Node('finish', 'saved', 'finish', 'Saved visible', target='current'),
            ), ('apply',), id=self.id)
        def bind_runtime(self, log, session):
            events.append('bind')
            if fail_bind:
                raise CheckpointError('Synthetic bind failure')
        def checkpoint(self, session):
            events.append(session.snapshot())
            if fail_write:
                raise CheckpointError('Synthetic write failure')
        def close_runtime(self):
            events.append('close')
    game = build_project(tmp_path)
    path = tmp_path / 'skills/example-goal/runtime.yaml'
    config = json.loads(path.read_text())
    config['workflow'] = {'id': LocalWorkflow.id, 'perception': {'id': MemoryObserver.id}}
    path.write_text(json.dumps(config))
    registry = RuntimeRegistry()
    registry.register_observer(MemoryObserver.id, lambda *_: MemoryObserver(ui))
    registry.register_workflow(LocalWorkflow.id, {('preferences', PACKAGE, 'goal_request')}, LocalWorkflow)
    result, = run_tasks(ui, None, None, Settings(limits=Limits(settle_seconds=0)), game, 'preferences',
        tmp_path / 'logs', project_root=tmp_path, autonomous_request=TaskContract(goal='Apply setting'),
        local_workflow=True, registry=registry, launch=True)
    return result, ui, events


def test_runtime_writes_before_input_and_after_result_and_always_closes(tmp_path):
    result, ui, events = run_checkpoint_ui(tmp_path)
    assert result['status'] == 'completed' and len(ui.actions) == 1 and result['api_calls'] == 0
    snapshots = [event['state'] for event in events if isinstance(event, dict)]
    inputs = [snapshot['pending'] for snapshot in snapshots if snapshot['pending']]
    assert inputs[0]['dispatch_status'] == 'requested'
    assert inputs[1]['dispatch_status'] == 'runtime_returned'
    assert snapshots[-1]['pending'] is None and snapshots[-1]['completion_outcome'] == 'already_done'
    assert events[0:2] == ['bind', 'launch'] and events[-1] == 'close'


def test_failed_write_prevents_input_and_failed_bind_prevents_launch(tmp_path):
    result, ui, events = run_checkpoint_ui(tmp_path, fail_write=True)
    assert result['status'] == 'stopped' and not ui.actions and events[-1] == 'close'
    result, ui, events = run_checkpoint_ui(tmp_path / 'bind', fail_bind=True)
    assert result['status'] == 'stopped' and not ui.actions and events == ['bind', 'close']


def test_interrupted_input_preserves_unknown_outcome(tmp_path):
    result, ui, events = run_checkpoint_ui(tmp_path, interrupt=True)
    assert result['status'] == 'interrupted' and len(ui.actions) == 1 and events[-1] == 'close'
    snapshot = [event for event in events if isinstance(event, dict)][-1]
    assert snapshot['state']['pending']['dispatch_status'] == 'unknown'
