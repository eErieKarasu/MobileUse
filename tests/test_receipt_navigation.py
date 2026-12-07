"""Recovery navigation keeps the original resource input and its accounting intact."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from core.contracts import ActionClaim, CapabilityGrant, GoalDecision, TaskContract
from core.planning import EffectAssessment, Subgoal
from examples.generic_goal import MemoryObserver, MemoryUI, PACKAGE, build_project, empty_claim
from mobile.device import ForegroundMismatch
from runtime.checkpoint import CheckpointError
from runtime.react import _validate_receipt_navigation
from runtime.application import generic_adapter
from settings import Limits, Settings
from tasks.graph import GraphWorkflow, Node, PendingTransition
from tasks.registry import RuntimeRegistry
from tasks.runner import run_tasks
from tasks.workflow import WorkflowViolation


def decision(action='tap', *, cost=None, operation=None, action_id='action-1'):
    args = {'x': 360, 'y': 405} if action == 'tap' else {'seconds': .1} if action == 'wait' else {}
    return GoalDecision(move={'action': action, 'args': args}, reason='Recover route to prior receipt',
        observation='settings', target='Apply preference',
        target_bounds={'left': 160, 'top': 350, 'right': 559, 'bottom': 459}, confidence=.99, risks=[],
        completion_evidence='Receipt navigation cannot finish' if action == 'finish' else '',
        plan=None, previous_effect=EffectAssessment(action_id=action_id, outcome='no_effect',
            subgoal_complete=False, evidence='Still returning to receipt'),
        operation=operation or {'tap': 'navigation', 'back': 'navigation', 'wait': 'observe',
                                'stop': 'none', 'finish': 'none'}[action],
        cost=cost or empty_claim(), expected_effect='Known result becomes visible')


@pytest.mark.parametrize('fault', ['finish', 'resource_operation', 'resource_claim', 'nonzero_cost'])
def test_recovery_rejects_resource_actions_and_completion(fault):
    session = generic_adapter(TaskContract(goal='Recover only')).session
    turn = decision()
    if fault == 'finish':
        turn = decision('finish')
    elif fault == 'resource_operation':
        turn = decision(operation='free_gacha')
    elif fault == 'resource_claim':
        turn = decision(cost=ActionClaim(capability='draw', units=1, resources=[],
                                        requires_receipt=True, evidence='Not allowed here'))
    else:
        turn = decision(cost=ActionClaim(capability=None, units=0,
            resources=[{'resource': 'credits', 'amount': 1}], requires_receipt=True, evidence='Not allowed'))
    with pytest.raises(WorkflowViolation):
        _validate_receipt_navigation(session, turn)


def run_recovery(tmp_path, *, fault=None):
    ui = MemoryUI(animate=False, fault='moved' if fault == 'stale' else None)
    events = []
    instances = []
    ui.display_rotation = lambda rotation: pytest.fail("Pending receipt must retain the viewport")
    ui.launch_app = lambda package: pytest.fail("Pending receipt must retain the screen")
    if fault == 'desktop':
        def desktop(package):
            raise ForegroundMismatch(['com.android.launcher'])
        ui.assert_foreground = desktop
    if fault == 'interrupted':
        def interrupted_tap(x, y):
            ui.actions.append((x, y))
            raise KeyboardInterrupt
        ui.tap = interrupted_tap

    class RecoveryWorkflow(GraphWorkflow):
        id = 'receipt-navigation-example'
        local_verification = True
        recovering_submission = True
        preferred_rotation = 0

        def __init__(self, observer, parameters):
            super().__init__(observer, (
                Node('draw', 'confirmation', 'tap', 'Original resource input', target='current', next=('finish',)),
                Node('finish', 'saved', 'finish', 'Verified saved result', target='current'),
            ), ('draw',), id=self.id)
            self.nav_state = None
            instances.append(self)

        def bind_runtime(self, log, session):
            # Stand in for restoring the exact old write-ahead resource action.
            turn = decision(cost=ActionClaim(capability='draw', units=1, resources=[],
                                             requires_receipt=True, evidence='Original free draw'), operation='draw')
            session.before_dispatch(turn, 'old-confirmation',
                fixed_subgoal=Subgoal(id='draw', goal='Original draw', expected_evidence='Result visible'))
            session.input_unknown()
            self.original = deepcopy(session.pending)
            self.pending = PendingTransition(self.nodes['draw'], 'confirmation')

        def checkpoint(self, session):
            events.append((self.nav_state, session.snapshot()))
            if fault == 'disk' and self.nav_state == 'requested':
                raise CheckpointError('Recovery write-ahead failure')

        def close_runtime(self):
            self.closed = True

        def receipt_navigation(self, observation):
            if observation.scene_id == 'saved':
                return None
            if fault == 'resource':
                return decision(operation='draw', cost=ActionClaim(capability='draw', units=1,
                    resources=[], requires_receipt=True, evidence='Forbidden retry'))
            return decision()

        def validate_recovery_candidate(self, observation, turn):
            bounds = observation.element('current').bounds
            if (bounds.left, bounds.top, bounds.right - 1, bounds.bottom - 1) != (
                    turn.target_bounds.left, turn.target_bounds.top,
                    turn.target_bounds.right, turn.target_bounds.bottom):
                raise WorkflowViolation('Recovery target moved')

        def reserve_recovery_input(self, turn, observation):
            self.nav_state = 'requested'

        def recovery_dispatched(self, turn):
            self.nav_state = 'runtime_returned'

        def recovery_input_unknown(self, turn, fingerprint):
            self.nav_state = 'unknown'

    game = build_project(tmp_path)
    path = tmp_path / 'skills/example-goal/runtime.yaml'
    config = json.loads(path.read_text())
    config['workflow'] = {'id': RecoveryWorkflow.id, 'perception': {'id': MemoryObserver.id}}
    config['allowed_capabilities'] = ['draw']
    config['capability_limits'] = [{'capability': 'draw', 'maximum': 1}]
    path.write_text(json.dumps(config))
    registry = RuntimeRegistry()
    registry.register_observer(MemoryObserver.id, lambda *_: MemoryObserver(ui))
    registry.register_workflow(RecoveryWorkflow.id, {('preferences', PACKAGE, 'goal_request')}, RecoveryWorkflow)
    result, = run_tasks(ui, None, None, Settings(limits=Limits(settle_seconds=0, max_steps=8)), game,
        'preferences', tmp_path / 'logs', project_root=tmp_path,
        autonomous_request=TaskContract(goal='Recover original draw', capabilities=[CapabilityGrant(capability='draw', maximum=1)]),
        local_workflow=True, registry=registry, launch=True)
    return result, ui, events, instances[0]


def test_recovery_navigation_does_not_replace_or_charge_the_original_pending(tmp_path):
    result, ui, events, workflow = run_recovery(tmp_path)
    assert result['status'] == 'completed' and len(ui.actions) == 1 and result['api_calls'] == 0
    journal = result['autonomy']['journal']
    assert len(journal) == 1 and journal[0]['dispatch_status'] == 'unknown'
    assert result['autonomy']['attempted'] == result['autonomy']['observed'] == {'draw': 1}
    assert journal[0]['effect_observations'][-1]['basis'] == 'local_workflow_recovered_receipt'
    assert events[0][0] == 'requested' and events[1][0] == 'runtime_returned'
    for _, snapshot in events[:2]:
        assert snapshot['state']['pending'] == workflow.original
        assert len(snapshot['state']['journal']) == 1
    assert workflow.closed


@pytest.mark.parametrize('fault', ['resource', 'stale', 'disk', 'interrupted', 'desktop'])
def test_failed_recovery_preserves_resource_pending_without_a_repeat(tmp_path, fault):
    result, ui, events, workflow = run_recovery(tmp_path, fault=fault)
    assert result['status'] == ('interrupted' if fault == 'interrupted' else 'stopped')
    assert len(ui.actions) == (1 if fault == 'interrupted' else 0)
    assert result['api_calls'] == 0
    assert result['autonomy']['pending_action'] == workflow.original
    assert result['autonomy']['attempted'] == {'draw': 1} and not result['autonomy']['observed']
    assert len(result['autonomy']['journal']) == 1 and workflow.closed
    if fault == 'interrupted':
        assert events[-1][0] == 'unknown'
    if fault == 'desktop':
        rows = [json.loads(row) for row in (Path(result['log_dir']) / 'actions.jsonl').read_text().splitlines()]
        assert any(row['event'] == 'launch_preserved_receipt' and row['action_id'] == 'action-1' for row in rows)
        assert not any(row['event'] in {'launch_requested', 'screenshot', 'receipt_navigation_requested'} for row in rows)
