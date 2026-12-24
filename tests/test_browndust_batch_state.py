"""Batch persistence tested at process interruption boundaries without a device."""
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
import pytest

from core.contracts import ActionClaim, CapabilityGrant, GoalDecision, ResourceAmount, ResourceLimit, TaskContract
from core.planning import EffectAssessment, Subgoal
from app_automation.apps.browndust2.gacha_batch_state import BatchState
from perception.observation import FrameInfo, ScreenObservation
from perception.screenshot import Screenshot
from runtime.application import generic_adapter
from runtime.checkpoint import CheckpointError, DurableState
from runtime.session import SessionViolation
from tasks.graph import GraphWorkflow, Node
from tasks.workflow import WorkflowViolation


BALANCE = {'paid': '0'}


class StateWorkflow(BatchState, GraphWorkflow):
    id = 'browndust2-state-test'
    def __init__(self, path, day='2026-11-13'):
        self.init_state()
        self.state_day = day
        self.state_path = path
        self.category_in_flight = self.submitted_count = self.switching_to = None
        self.cleared = {}
        self.previous_empty = None
        self.opened = set()
        super().__init__(SimpleNamespace(id='local', fingerprint='local'), (
            Node('open_batch', 'category', 'tap', 'Open free confirmation', target='entry', next=('commit_batch',)),
            Node('commit_batch', 'confirmation', 'tap', 'Commit free batch', target='confirm', next=('finish',)),
            Node('finish', 'result', 'finish', 'Both categories verified', target='result'),
        ), ('open_batch',), id=self.id)


def session(budget=10):
    return generic_adapter(TaskContract(goal='All free batches',
        capabilities=[CapabilityGrant(capability='free_gacha', maximum=budget)],
        resources=[ResourceLimit(resource='credits', maximum=0)])).session


def log(tmp_path):
    return SimpleNamespace(path=tmp_path / 'run', event=lambda *args, **kwargs: None)


def requested(path, tmp_path, *, day='2026-11-13'):
    flow, ledger = StateWorkflow(path, day), session()
    flow.bind_runtime(log(tmp_path), ledger)
    image = BytesIO()
    Image.new('RGB', (10, 10)).save(image, format='PNG')
    frame = FrameInfo.from_screen(Screenshot.from_png(image.getvalue()))
    flow.observation = ScreenObservation(frame=frame, observer_id='local', scene_id='confirmation',
                                         scene_status='known', overlay_state='present')
    flow.node = flow.nodes['commit_batch']
    flow.category_in_flight, flow.submitted_count = 'costume', '2'
    flow.balance_before = flow.balance_after = dict(BALANCE)
    flow.submissions['costume'] = dict(count=2, balance_before=dict(BALANCE), frame='before', run='original', receipt=None)
    turn = GoalDecision(move={'action': 'tap', 'args': {'x': 5, 'y': 5}}, reason='Free confirmation',
        observation='confirmation', target='Confirm', target_bounds={'left': 0, 'top': 0, 'right': 9, 'bottom': 9},
        confidence=1.0, risks=[], completion_evidence='', plan=None,
        previous_effect=EffectAssessment(action_id=None, outcome='none', subgoal_complete=False, evidence=''),
        expected_effect='Result visible', operation='free_gacha', cost=ActionClaim(capability='free_gacha', units=2,
            resources=[ResourceAmount(resource='credits', amount=0)], requires_receipt=True, evidence='Free 2'))
    ledger.before_dispatch(turn, 'before', fixed_subgoal=Subgoal(id='commit_batch', goal='Free batch', expected_evidence='Result'))
    flow.checkpoint(ledger)
    return flow, ledger


def settle(flow, ledger):
    ledger.commit_workflow_receipt(EffectAssessment(action_id=ledger.pending['id'], outcome='observed',
        subgoal_complete=False, evidence='Result and unchanged HUD'), 'result', recovered=True)
    flow.checkpoint(ledger)


def test_requested_input_has_category_action_binding_and_recovers_without_new_input(tmp_path):
    path = tmp_path / 'state.json'
    flow, ledger = requested(path, tmp_path)
    saved = json.loads(path.read_text())
    assert saved['pending_node'] == 'commit_batch'
    assert saved['submissions']['costume']['action_id'] == ledger.pending['id']
    assert saved['session']['state']['pending']['dispatch_status'] == 'requested'
    flow.close_runtime()
    restored, recovered = StateWorkflow(path), session()
    restored.bind_runtime(log(tmp_path), recovered)
    try:
        assert restored.pending.node.id == 'commit_batch' and restored.recovering_submission
        assert recovered.pending['dispatch_status'] == 'requested'
        assert restored.opened == {'costume'} and restored.cleared == {}
        settle(restored, recovered)
        assert recovered.attempted == recovered.observed == {'free_gacha': 2}
        assert restored.submissions['costume']['receipt']['basis'] == 'local_workflow_recovered_receipt'
    finally:
        restored.close_runtime()


@pytest.mark.parametrize('outcome', ['unsettled', 'settled', 'inconsistent'])
def test_three_balance_checkpoint_is_validated_before_projecting_into_paid_only_state(tmp_path, outcome):
    path = tmp_path / 'state.json'
    flow, ledger = requested(path, tmp_path)
    if outcome == 'settled':
        settle(flow, ledger)
    flow.close_runtime()
    old = json.loads(path.read_text())
    old['version'] = 1
    for balance in (old['balance_before'], old['balance_after'], old['submissions']['costume']['balance_before']):
        balance.update(free='61627', tickets='186')
    if outcome == 'inconsistent':
        old['submissions']['costume']['balance_before']['tickets'] = '185'
    path.write_text(json.dumps(old))
    restored, recovered = StateWorkflow(path), session()
    if outcome == 'inconsistent':
        with pytest.raises(WorkflowViolation, match='回执不一致'):
            restored.bind_runtime(log(tmp_path), recovered)
        assert json.loads(path.read_text()) == old
        return
    restored.bind_runtime(log(tmp_path), recovered)
    try:
        assert json.loads(path.read_text()) == old
        assert recovered.journal == ledger.journal and recovered.pending == ledger.pending
        assert restored.recovering_submission == (outcome == 'unsettled')
        restored.checkpoint(recovered)
        current = json.loads(path.read_text())
        assert current['version'] == 2
        assert current['session'] == old['session']
        assert current['balance_before'] == current['balance_after'] == {'paid': '0'}
        assert current['submissions']['costume'] == {**old['submissions']['costume'], 'balance_before': {'paid': '0'}}
    finally:
        restored.close_runtime()


def test_receipt_saved_before_graph_transition_is_not_lost_on_restart(tmp_path):
    path = tmp_path / 'state.json'
    flow, ledger = requested(path, tmp_path)
    flow.pending = SimpleNamespace(node=flow.nodes['commit_batch'], before='confirmation')
    settle(flow, ledger)
    flow.close_runtime()
    restored, recovered = StateWorkflow(path), session()
    restored.bind_runtime(log(tmp_path), recovered)
    try:
        assert recovered.pending is None and restored.pending.node.id == 'commit_batch'
        assert not restored.recovering_submission and restored.submissions['costume']['receipt']
        assert len(recovered.journal) == 1 and restored.opened == {'costume'}
    finally:
        restored.close_runtime()


def test_completed_same_day_recheck_keeps_submissions_and_next_day_archives(tmp_path):
    path = tmp_path / 'state.json'
    flow, ledger = requested(path, tmp_path)
    settle(flow, ledger)
    flow.node = flow.nodes['finish']
    flow.completion_outcome = 'completed'
    ledger.complete_workflow(Subgoal(id='finish', goal='All free batches', expected_evidence='Both categories absent'),
                             'Both categories absent and balance unchanged', 'final')
    flow.checkpoint(ledger)
    flow.close_runtime()
    same, same_session = StateWorkflow(path), session()
    same.bind_runtime(log(tmp_path), same_session)
    try:
        assert same.opened == {'costume'} and not same.cleared
        same.checkpoint(same_session)
        assert json.loads(path.read_text())['completed']
    finally:
        same.close_runtime()
    next_day, next_session = StateWorkflow(path, '2026-11-14'), session(budget=8)
    next_day.bind_runtime(log(tmp_path), next_session)
    try:
        assert not next_day.resumed and not next_session.journal and not next_day.submissions
        assert json.loads((tmp_path / 'state-2026-11-13.json').read_text())['completed']
        next_day.checkpoint(next_session)
        assert json.loads(path.read_text())['day'] == '2026-11-14'
    finally:
        next_day.close_runtime()


def test_calendar_rollover_preserves_unresolved_submission(tmp_path):
    path = tmp_path / 'state.json'
    flow, ledger = requested(path, tmp_path, day='2026-11-12')
    ledger.input_unknown()
    flow.checkpoint(ledger)
    flow.close_runtime()
    restored, recovered = StateWorkflow(path, '2026-11-13'), session()
    restored.bind_runtime(log(tmp_path), recovered)
    try:
        assert restored.state_day == '2026-11-12' and restored.recovering_submission
        assert recovered.pending['dispatch_status'] == 'unknown'
        assert not (tmp_path / 'state-2026-11-12.json').exists()
    finally:
        restored.close_runtime()


def test_settled_navigation_does_not_leave_a_stale_graph_pending(tmp_path):
    path = tmp_path / 'state.json'
    flow, ledger = requested(path, tmp_path)
    settle(flow, ledger)
    flow.pending = SimpleNamespace(node=flow.nodes['open_batch'], before='category')
    flow.checkpoint(ledger)
    flow.close_runtime()
    restored, recovered = StateWorkflow(path), session()
    restored.bind_runtime(log(tmp_path), recovered)
    try:
        assert recovered.pending is None and restored.pending is None
        assert restored.submissions['costume']['receipt']
    finally:
        restored.close_runtime()


@pytest.mark.parametrize('fault', ['completed_pending', 'action_id', 'count', 'contract', 'missing_node', 'no_baseline'])
def test_inconsistent_state_is_never_overwritten_or_archived(tmp_path, fault):
    path = tmp_path / 'state.json'
    flow, ledger = requested(path, tmp_path, day='2026-11-12')
    flow.close_runtime()
    data = json.loads(path.read_text())
    if fault == 'completed_pending':
        data['completed'] = True
    elif fault == 'action_id':
        data['submissions']['costume']['action_id'] = 'action-99'
    elif fault == 'count':
        data['submissions']['costume']['count'] = 1
    elif fault == 'contract':
        data['session']['contract_sha256'] = 'foreign'
    elif fault == 'no_baseline':
        data['balance_before'] = data['submissions']['costume']['balance_before'] = None
    else:
        data['pending_node'] = None
    path.write_text(json.dumps(data))
    before = path.read_bytes()
    restored = StateWorkflow(path)
    with pytest.raises((WorkflowViolation, SessionViolation)):
        restored.bind_runtime(log(tmp_path), session())
    assert path.read_bytes() == before and not (tmp_path / 'state-2026-11-12.json').exists()
    with DurableState(path) as unlocked:
        assert unlocked.load() == data


def test_changed_authorization_cannot_replace_same_day_pending_state(tmp_path):
    path = tmp_path / 'state.json'
    flow, ledger = requested(path, tmp_path)
    flow.close_runtime()
    before = path.read_bytes()
    restored = StateWorkflow(path)
    with pytest.raises(SessionViolation):
        restored.bind_runtime(log(tmp_path), session(budget=8))
    assert path.read_bytes() == before
    with DurableState(path) as unlocked:
        assert unlocked.load()['session']['state']['pending']['dispatch_status'] == 'requested'


def test_atomic_failure_after_transport_keeps_requested_input_recoverable(tmp_path, monkeypatch):
    path = tmp_path / 'state.json'
    flow, ledger = requested(path, tmp_path)
    before = path.read_bytes()
    ledger.dispatched()
    with monkeypatch.context() as failure:
        def disk_error(*args):
            raise OSError('Synthetic disk error')
        failure.setattr('runtime.checkpoint.os.replace', disk_error)
        with pytest.raises(CheckpointError):
            flow.checkpoint(ledger)
    assert path.read_bytes() == before
    flow.close_runtime()
    restored, recovered = StateWorkflow(path), session()
    restored.bind_runtime(log(tmp_path), recovered)
    try:
        assert recovered.pending['dispatch_status'] == 'requested' and restored.recovering_submission
        settle(restored, recovered)
        assert len(recovered.journal) == 1 and recovered.observed == {'free_gacha': 2}
    finally:
        restored.close_runtime()


def empty_failed_attempt(tmp_path):
    path = tmp_path / 'state.json'
    flow, ledger = StateWorkflow(path), session()
    flow.bind_runtime(log(tmp_path), ledger)
    flow.checkpoint(ledger)
    flow.close_runtime()
    original_run = tmp_path / 'run'
    original_run.mkdir()
    result = dict(status='interrupted', executed_actions=0, autonomy=ledger.result())
    (original_run / 'result.json').write_text(json.dumps(result))
    (original_run / 'actions.jsonl').write_text('')
    return path, result


def test_failed_attempt_with_no_task_input_is_archived_before_independent_fresh_run(tmp_path):
    path, result = empty_failed_attempt(tmp_path)
    original_state, original_result = path.read_bytes(), (tmp_path / 'run/result.json').read_bytes()
    flow, ledger = StateWorkflow(path), session()
    flow.bind_runtime(log(tmp_path), ledger)
    try:
        archive = Path(flow.fresh_attempt_archive)
        assert json.loads(archive.read_text()) == json.loads(original_state)
        assert path.read_bytes() == original_state  # bind only archives; no replacement yet.
        assert not flow.resumed and not ledger.journal and not flow.submissions
        assert flow.fresh_attempt_archive == str(archive)
        assert (tmp_path / 'run/result.json').read_bytes() == original_result
        flow.checkpoint(ledger)
        assert archive.exists() and not json.loads(path.read_text())['completed']
    finally:
        flow.close_runtime()


def test_later_day_empty_failure_stays_recoverable_until_explicit_fresh_run(tmp_path):
    path, _ = empty_failed_attempt(tmp_path)
    original = path.read_bytes()
    next_day = '2026-11-19'
    recovery = StateWorkflow(path, next_day)
    recovery.bind_runtime(log(tmp_path), session())
    try:
        assert recovery.resumed and recovery.state_day == '2026-11-13'
        assert recovery.fresh_attempt_archive is None
    finally:
        recovery.close_runtime()
    fresh = StateWorkflow(path, next_day)
    fresh.require_fresh_runtime = True
    fresh.bind_runtime(log(tmp_path), session())
    try:
        assert not fresh.resumed and fresh.state_day == next_day
        assert json.loads(Path(fresh.fresh_attempt_archive).read_text()) == json.loads(original)
        assert path.read_bytes() == original
    finally:
        fresh.close_runtime()


def test_future_attempt_cannot_be_archived_or_replaced(tmp_path):
    path, _ = empty_failed_attempt(tmp_path)
    original = path.read_bytes()
    flow = StateWorkflow(path, '2026-11-12')
    flow.require_fresh_runtime = True
    with pytest.raises(WorkflowViolation, match='日期晚于'):
        flow.bind_runtime(log(tmp_path), session())
    assert path.read_bytes() == original and not list(tmp_path.glob('state-attempt-*.json'))


@pytest.mark.parametrize('fault', ['missing_result', 'not_failed', 'executed_navigation', 'nonempty_result_journal'])
def test_empty_state_without_consistent_terminal_zero_input_result_is_resumed(tmp_path, fault):
    path, result = empty_failed_attempt(tmp_path)
    result_path = tmp_path / 'run/result.json'
    if fault == 'missing_result':
        result_path.unlink()
    else:
        if fault == 'not_failed':
            result['status'] = 'completed'
        elif fault == 'executed_navigation':
            result['executed_actions'] = 1
        else:
            result['autonomy']['journal'] = [{'operation': 'navigation'}]
        result_path.write_text(json.dumps(result))
    original_state = path.read_bytes()
    flow, ledger = StateWorkflow(path), session()
    flow.bind_runtime(log(tmp_path), ledger)
    try:
        assert flow.resumed and flow.fresh_attempt_archive is None
        assert not list(tmp_path.glob('state-attempt-*.json'))
        assert path.read_bytes() == original_state
    finally:
        flow.close_runtime()


def test_empty_failed_attempt_archive_write_failure_keeps_current_state(tmp_path, monkeypatch):
    path, _ = empty_failed_attempt(tmp_path)
    original_state = path.read_bytes()
    flow = StateWorkflow(path)
    with monkeypatch.context() as failure:
        def disk_error(*args):
            raise OSError('Synthetic archive write failure')
        failure.setattr('runtime.checkpoint.os.replace', disk_error)
        with pytest.raises(CheckpointError):
            flow.bind_runtime(log(tmp_path), session())
    assert path.read_bytes() == original_state
    assert not list(tmp_path.glob('state-attempt-*.json'))
    with DurableState(path) as unlocked:
        assert unlocked.load()['session']['state']['journal'] == []


def test_navigation_journal_inconsistent_with_original_result_cannot_be_fresh(tmp_path):
    path, _ = empty_failed_attempt(tmp_path)
    flow, ledger = StateWorkflow(path), session()
    flow.bind_runtime(log(tmp_path), ledger)
    turn = GoalDecision(move={'action': 'tap', 'args': {'x': 5, 'y': 5}}, reason='Open category',
        observation='home', target='Category', target_bounds={'left': 0, 'top': 0, 'right': 9, 'bottom': 9},
        confidence=1.0, risks=[], completion_evidence='', plan=None,
        previous_effect=EffectAssessment(action_id=None, outcome='none', subgoal_complete=False, evidence=''),
        expected_effect='Category visible', operation='navigation', cost=ActionClaim(capability=None, units=0,
            resources=[], requires_receipt=False, evidence=''))
    ledger.before_dispatch(turn, 'home', fixed_subgoal=Subgoal(id='open_batch', goal='Open category', expected_evidence='Category'))
    ledger.dispatched()
    ledger.commit_observation(EffectAssessment(action_id=ledger.pending['id'], outcome='observed',
        subgoal_complete=False, evidence='Category visible'), 'category')
    flow.checkpoint(ledger)
    flow.close_runtime()
    archives_before = set(tmp_path.glob('state-attempt-*.json'))
    restored, recovered = StateWorkflow(path), session()
    restored.bind_runtime(log(tmp_path), recovered)
    try:
        assert restored.resumed and restored.fresh_attempt_archive is None
        assert recovered.journal[0]['operation'] == 'navigation'
        assert set(tmp_path.glob('state-attempt-*.json')) == archives_before
    finally:
        restored.close_runtime()


def test_existing_empty_attempt_archive_must_match_complete_original_state(tmp_path):
    path, _ = empty_failed_attempt(tmp_path)
    flow = StateWorkflow(path)
    flow.bind_runtime(log(tmp_path), session())
    archive = Path(flow.fresh_attempt_archive)
    flow.close_runtime()
    original_state = path.read_bytes()
    archive.write_text(json.dumps({'conflicting': 'archive'}))
    with pytest.raises(WorkflowViolation, match='归档'):
        StateWorkflow(path).bind_runtime(log(tmp_path), session())
    assert path.read_bytes() == original_state


def failed_navigation_attempt(tmp_path, outcome='observed'):
    from copy import deepcopy
    path, _ = empty_failed_attempt(tmp_path)
    flow, ledger = StateWorkflow(path), session()
    flow.bind_runtime(log(tmp_path), ledger)
    turn = GoalDecision(move={'action': 'tap', 'args': {'x': 5, 'y': 5}}, reason='Open category',
        observation='home', target='Category', target_bounds={'left': 0, 'top': 0, 'right': 9, 'bottom': 9},
        confidence=1.0, risks=[], completion_evidence='', plan=None,
        previous_effect=EffectAssessment(action_id=None, outcome='none', subgoal_complete=False, evidence=''),
        expected_effect='Category visible', operation='navigation', cost=ActionClaim(capability=None, units=0,
            resources=[], requires_receipt=False, evidence=''))
    ledger.before_dispatch(turn, 'home', fixed_subgoal=Subgoal(id='open_batch', goal='Open category', expected_evidence='Category'))
    requested_input = deepcopy(ledger.pending)
    ledger.dispatched()
    ledger.commit_observation(EffectAssessment(action_id=ledger.pending['id'], outcome=outcome,
        subgoal_complete=False, evidence='Navigation observation'), 'category', basis='workflow_observation')
    flow.visits = {'open_batch': 1}
    flow.pending = SimpleNamespace(node=flow.nodes['open_batch'], before='home')
    flow.checkpoint(ledger)
    flow.close_runtime()
    result = dict(status='interrupted', executed_actions=1, autonomy=ledger.result())
    (tmp_path / 'run/result.json').write_text(json.dumps(result))
    event = dict(event='action_requested', workflow_node='open_batch', autonomous_action=requested_input,
                 action=requested_input['move'], frame_fingerprint='home')
    (tmp_path / 'run/actions.jsonl').write_text(json.dumps(event) + '\n')
    return path, result, event


@pytest.mark.parametrize('outcome', ['observed', 'no_effect', 'unexpected'])
def test_settled_workflow_navigation_can_archive_to_fresh_with_source_hashes(tmp_path, outcome):
    import hashlib
    path, _, _ = failed_navigation_attempt(tmp_path, outcome)
    state_bytes = path.read_bytes()
    result_bytes = (tmp_path / 'run/result.json').read_bytes()
    actions_bytes = (tmp_path / 'run/actions.jsonl').read_bytes()
    flow, ledger = StateWorkflow(path), session()
    flow.bind_runtime(log(tmp_path), ledger)
    try:
        assert not flow.resumed and ledger.journal == [] and flow.pending is None
        archive = Path(flow.fresh_attempt_archive)
        assert json.loads(archive.read_text()) == json.loads(state_bytes)
        assert json.loads(archive.read_text())['session']['state']['journal'][0]['outcome'] == outcome
        assert path.read_bytes() == state_bytes  # write-ahead archive, no source replacement in bind.
        proof = json.loads(archive.with_suffix('.provenance.json').read_text())
        assert proof['navigation_inputs'] == 1
        for name, data in [('state', state_bytes), ('result', result_bytes), ('actions', actions_bytes)]:
            assert proof['sources'][name]['sha256'] == hashlib.sha256(data).hexdigest()
        assert (tmp_path / 'run/result.json').read_bytes() == result_bytes
        assert (tmp_path / 'run/actions.jsonl').read_bytes() == actions_bytes
    finally:
        flow.close_runtime()


@pytest.mark.parametrize('fault', ['result_ledger', 'requested_frame', 'resource_claim'])
def test_navigation_fresh_restart_requires_original_journal_and_transport_to_match(tmp_path, fault):
    path, result, event = failed_navigation_attempt(tmp_path)
    if fault == 'result_ledger':
        result['autonomy']['journal'][0]['evidence'] = 'Changed historical interpretation'
        (tmp_path / 'run/result.json').write_text(json.dumps(result))
    elif fault == 'requested_frame':
        event['frame_fingerprint'] = 'another-frame'
        (tmp_path / 'run/actions.jsonl').write_text(json.dumps(event) + '\n')
    else:
        event['autonomous_action']['claim']['resources'] = [{'resource': 'credits', 'amount': 0}]
        (tmp_path / 'run/actions.jsonl').write_text(json.dumps(event) + '\n')
    state_bytes = path.read_bytes()
    flow, ledger = StateWorkflow(path), session()
    flow.bind_runtime(log(tmp_path), ledger)
    try:
        assert flow.resumed and flow.fresh_attempt_archive is None
        assert ledger.journal[0]['operation'] == 'navigation'
        assert path.read_bytes() == state_bytes
    finally:
        flow.close_runtime()


def test_old_tap_navigation_remains_original_when_current_node_becomes_back(tmp_path):
    from dataclasses import replace
    path, _, _ = failed_navigation_attempt(tmp_path, 'no_effect')
    flow = StateWorkflow(path)
    flow.nodes['open_batch'] = replace(flow.nodes['open_batch'], action='back', target=None)
    flow.require_fresh_runtime = True
    flow.bind_runtime(log(tmp_path), session())
    try:
        assert not flow.resumed
        old = json.loads(Path(flow.fresh_attempt_archive).read_text())
        assert old['session']['state']['journal'][0]['move']['action'] == 'tap'
        assert old['session']['state']['journal'][0]['outcome'] == 'no_effect'
    finally:
        flow.close_runtime()


@pytest.mark.parametrize('transport', ['requested', 'runtime_returned', 'unknown'])
def test_explicit_fresh_run_cancels_only_original_pending_navigation_without_settling(tmp_path, transport):
    from copy import deepcopy
    path, _ = empty_failed_attempt(tmp_path)
    flow, ledger = StateWorkflow(path), session()
    flow.bind_runtime(log(tmp_path), ledger)
    turn = GoalDecision(move={'action': 'tap', 'args': {'x': 5, 'y': 5}}, reason='Open category',
        observation='home', target='Category', target_bounds={'left': 0, 'top': 0, 'right': 9, 'bottom': 9},
        confidence=1.0, risks=[], completion_evidence='', plan=None,
        previous_effect=EffectAssessment(action_id=None, outcome='none', subgoal_complete=False, evidence=''),
        expected_effect='Category visible', operation='navigation', cost=ActionClaim(capability=None, units=0,
            resources=[], requires_receipt=False, evidence=''))
    ledger.before_dispatch(turn, 'home', fixed_subgoal=Subgoal(id='open_batch', goal='Open category', expected_evidence='Category'))
    original_request = deepcopy(ledger.pending)
    if transport == 'runtime_returned':
        ledger.dispatched()
    elif transport == 'unknown':
        ledger.input_unknown()
    flow.node = flow.nodes['open_batch']
    flow.visits = {'open_batch': 1}
    flow.pending = SimpleNamespace(node=flow.node, before='home')
    flow.checkpoint(ledger)
    flow.close_runtime()
    result = dict(status='interrupted', executed_actions=int(transport == 'runtime_returned'), autonomy=ledger.result())
    (tmp_path / 'run/result.json').write_text(json.dumps(result))
    event = dict(event='action_requested', workflow_node='open_batch', autonomous_action=original_request,
                 action=original_request['move'], frame_fingerprint='home')
    (tmp_path / 'run/actions.jsonl').write_text(json.dumps(event) + '\n')
    original_state = path.read_bytes()
    fresh, fresh_ledger = StateWorkflow(path), session()
    fresh.require_fresh_runtime = True
    fresh.bind_runtime(log(tmp_path), fresh_ledger)
    try:
        archived = json.loads(Path(fresh.fresh_attempt_archive).read_text())
        assert archived['session']['state']['pending'] == ledger.pending
        assert archived['session']['state']['pending']['dispatch_status'] == transport
        assert archived['session']['state']['journal'][-1]['outcome'] != 'observed'
        proof = json.loads(Path(fresh.fresh_attempt_archive).with_suffix('.provenance.json').read_text())
        assert proof['cancelled_navigation_pending'] == ledger.pending
        assert not fresh.resumed and fresh_ledger.pending is None and fresh_ledger.journal == []
        assert path.read_bytes() == original_state
    finally:
        fresh.close_runtime()


@pytest.mark.parametrize('day', ['2026-11-13', '2026-11-19'])
def test_fresh_required_rejects_resource_recovery_without_overwriting_state(tmp_path, day):
    path = tmp_path / 'state.json'
    original, _ = requested(path, tmp_path)
    original.close_runtime()
    before = path.read_bytes()
    fresh = StateWorkflow(path, day)
    fresh.require_fresh_runtime = True
    with pytest.raises(WorkflowViolation, match='独立完整尝试'):
        fresh.bind_runtime(log(tmp_path), session())
    assert path.read_bytes() == before
    with DurableState(path) as unlocked:
        assert unlocked.load()['session']['state']['pending']['claim']['requires_receipt']
    resumed, ledger = StateWorkflow(path), session()
    resumed.bind_runtime(log(tmp_path), ledger)
    try:
        assert resumed.resumed and ledger.pending['claim']['requires_receipt']
    finally:
        resumed.close_runtime()


@pytest.mark.parametrize('day', ['2026-11-13', '2026-11-19'])
def test_fresh_required_rejects_unprovable_navigation_state_without_overwrite(tmp_path, day):
    path, _ = empty_failed_attempt(tmp_path)
    (tmp_path / 'run/result.json').unlink()
    before = path.read_bytes()
    fresh = StateWorkflow(path, day)
    fresh.require_fresh_runtime = True
    with pytest.raises(WorkflowViolation, match='独立完整尝试'):
        fresh.bind_runtime(log(tmp_path), session())
    assert path.read_bytes() == before


def test_inherited_navigation_verifies_original_prefix_and_per_run_action_count(tmp_path):
    from copy import deepcopy
    path, prior, _ = failed_navigation_attempt(tmp_path)
    current_run = tmp_path / 'resumed_run'
    current_run.mkdir()
    second = deepcopy(prior['autonomy']['journal'][0])
    second.update(id='action-2', frame_fingerprint='second', outcome='runtime_returned')
    second.pop('effect_observations')
    current = deepcopy(prior)
    current['autonomy']['journal'].append(second)
    original_request = deepcopy(second)
    original_request.update(dispatch_status='requested', outcome='dispatch_requested')
    events = [dict(event='batch_state_restored', previous_run=str(tmp_path / 'run')),
              dict(event='action_requested', workflow_node='open_batch', autonomous_action=original_request,
                   action=second['move'], frame_fingerprint='second')]
    result_path = current_run / 'result.json'
    result_path.write_text(json.dumps(current))
    (current_run / 'actions.jsonl').write_text('\n'.join(json.dumps(event) for event in events) + '\n')
    ancestors = BatchState._verify_navigation_sources(tmp_path, result_path, current, current['autonomy']['journal'])
    assert len(ancestors) == 1 and ancestors[0]['result']['path'] == str(tmp_path / 'run/result.json')
    prior['autonomy']['journal'][0]['outcome'] = 'unexpected'
    (tmp_path / 'run/result.json').write_text(json.dumps(prior))
    with pytest.raises(ValueError, match='differs'):
        BatchState._verify_navigation_sources(tmp_path, result_path, current, current['autonomy']['journal'])
