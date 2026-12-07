"""Offline fixed graph, recovery handoff and transaction regressions."""
import io
import json

from PIL import Image
import pytest

from core.contracts import CapabilityGrant, GoalDecision, GoalGuard, ResourceLimit, TaskContract
from core.planning import EffectAssessment, PlanProposal, Subgoal
from examples.generic_goal import PACKAGE, MemoryObserver, build_project, empty_claim
from mobile.adb import DeviceError
from models.base import Reply
from perception.observation import Evidence, FrameInfo, ScreenObservation, VisualElement
from perception.screenshot import Screenshot
from perception.types import Box
from settings import Limits, Settings
from tasks.graph import GraphWorkflow, Node, ResourceStage, SwipeInTarget
from tasks.registry import RuntimeRegistry
from tasks.runner import run_tasks
from tasks.workflow import WorkflowScreenChanged, WorkflowViolation


class LocalUI:
    def __init__(self, scene, *, commit='ok'):
        self.scene, self.commit = scene, commit
        self.actions, self.frames = [], {}
        self.captures = 0
        self.advancing = False
        self.closed = False

    def set_deadline(self, deadline):
        pass

    def assert_foreground(self, package):
        assert package == PACKAGE

    def screenshot(self):
        self.captures += 1
        stream = io.BytesIO()
        # The entire image changes; decisions use local control evidence.
        Image.new('RGB', (160, 160), (30 * self.captures % 256, 80, 140)).save(stream, format='PNG')
        screen = Screenshot.from_png(stream.getvalue())
        bounds = Box(left=40, top=40, right=120, bottom=120)
        target = VisualElement(id='target', key='target', bounds=bounds, name=self.scene,
            role='button', enabled=True, occluded=False, evidence=[Evidence(source='ui_tree',
                producer='fixture', frame_fingerprint=screen.fingerprint, region=bounds)])
        unknown = self.scene == 'recovery'
        self.frames[screen.fingerprint] = ScreenObservation(frame=FrameInfo.from_screen(screen),
            observer_id=MemoryObserver.id, scene_id=None if unknown else self.scene,
            scene_status='unknown' if unknown else 'known',
            overlay_state='present' if self.scene == 'popup' else 'not_observed', elements=[target])
        return screen

    def tap(self, x, y):
        assert 40 <= x < 120 and 40 <= y < 120
        self.actions.append(self.scene)
        if self.scene == 'confirm':
            if self.commit == 'input_unknown':
                raise DeviceError('Synthetic uncertain input')
            self.advancing = self.commit == 'ok'
            return
        self.scene = {'recovery': 'home', 'home': 'done', 'available': 'confirm'}[self.scene]

    def back(self):
        assert self.scene == 'popup'
        self.actions.append(self.scene)
        self.scene = 'home'

    def wait(self, seconds):
        if self.advancing and seconds > 0:
            self.scene = 'done'
            self.advancing = False


class Planner:
    def __init__(self, *, navigation_only=True, target='recovery', prior_inputs=0):
        self.calls = 0
        self.navigation_only, self.target, self.prior_inputs = navigation_only, target, prior_inputs

    def plan_task(self, screen, context, timeout):
        self.calls += 1
        assert context['workflow_recovery']['navigation_only'] is self.navigation_only
        assert len(context['autonomy']['journal']) == self.prior_inputs
        assert context['autonomy']['pending_action'] is None
        assert self.calls == 1
        turn = GoalDecision(move={'action': 'tap', 'args': {'x': 80, 'y': 80}},
            target=self.target, target_bounds=dict(left=40, top=40, right=119, bottom=119),
            reason='Recover to home', observation='unknown', confidence=.99, risks=[],
            completion_evidence='', operation='navigation', cost=empty_claim(),
            plan=PlanProposal(subgoals=[Subgoal(id='recover', goal='Recover home', expected_evidence='Home')],
                              active_subgoal='recover', revision_reason='Recover fixed workflow'),
            previous_effect=EffectAssessment(action_id=None, outcome='none', subgoal_complete=False, evidence=''),
            expected_effect='Home appears')
        return Reply(turn.model_dump_json(), 0, {})


class Guard:
    def __init__(self):
        self.phases = []

    def review(self, screen, decision, context, timeout):
        phase = context['verification_phase']
        self.phases.append(phase)
        pending = context['autonomy']['pending_action']
        scene = context['observation']['scene_id']
        effect = EffectAssessment(action_id=None, outcome='none', subgoal_complete=False, evidence='')
        if pending:
            resource = context['workflow_resource']
            assert resource['reviewing_receipt']
            assert scene == {'prepare': 'confirm', 'commit': 'done'}[resource['phase']]
            assert resource['expected_effect'] == pending['expected_effect']
            effect = EffectAssessment(action_id=pending['id'], outcome='observed',
                subgoal_complete=resource['phase'] == 'commit', evidence=scene)
        verdict = GoalGuard(allow=True, screen_safe=True, target_safe=True, risks=[],
            resource='free' if decision.cost.capability else 'none', reason='Current fixture evidence',
            completion_verified=scene == 'done', same_page=True, target_unchanged=True,
            background_only_change=True, within_goal=True, operation=decision.operation,
            cost=decision.cost, previous_effect=effect)
        return Reply(verdict.model_dump_json(), 0, {})


def run_fixed(root, ui, make_graph, *, resource=False, planner=None, **limit_overrides):
    game = build_project(root)
    manifest = root / 'skills/example-goal/runtime.yaml'
    data = json.loads(manifest.read_text())
    data['workflow'] = {'id': 'fixed-test', 'perception': {'id': 'memory-ui'}}
    contract = TaskContract(goal='Use the current fixture')
    if resource:
        data.update(allowed_capabilities=['once'], capability_limits=[dict(capability='once', maximum=1)])
        contract = TaskContract(goal=contract.goal, capabilities=[CapabilityGrant(capability='once', maximum=1)],
                                resources=[ResourceLimit(resource='credits', maximum=1)])
    manifest.write_text(json.dumps(data))
    registry = RuntimeRegistry()
    registry.register_observer('memory-ui', lambda binding, root: MemoryObserver(ui))
    registry.register_workflow('fixed-test', {('preferences', PACKAGE, 'goal_request')}, make_graph)
    planner, guard = planner or Planner(), Guard()
    result = run_tasks(ui, planner, guard, Settings(limits=Limits(settle_seconds=0, **limit_overrides)), game, 'preferences',
        root/'logs', project_root=root, autonomous_request=contract, registry=registry, local_workflow=True)[0]
    assert ui.closed
    return result, planner, guard


def recovery_graph(observer, parameters):
    return GraphWorkflow(observer, (
        Node('apply', 'home', 'tap', 'Apply preference', target='target', next=('done',)),
        Node('done', 'done', 'finish', 'Result verified', target='target'),
    ), ('apply',), id='fixed-test')


@pytest.mark.parametrize('review, max_steps, final_scene, expected', [
    (False, 6, 'third', 'completed'), (True, 6, 'third', 'completed'),
    (False, 2, 'third', 'Maximum steps reached'),
    (False, 6, 'recovery', 'Candidate replan limit reached'),
])
def test_replaced_navigation_is_reobserved_within_task_budget(tmp_path, review, max_steps, final_scene, expected):
    pages = ('first', 'second', 'third')

    class ChangingUI(LocalUI):
        def screenshot(self):
            if self.captures == 1:
                self.scene = 'second'
            if self.captures == 3:
                self.scene = final_scene
            return super().screenshot()

        def tap(self, x, y):
            self.actions.append(self.scene)
            self.scene = 'done'

    class NavigationGraph(GraphWorkflow):
        def validate_candidate(self, observation, decision):
            if (self.observation.scene_id in pages and observation.scene_id in pages
                    and self.observation.scene_id != observation.scene_id):
                raise WorkflowScreenChanged('Navigation screen replaced')
            super().validate_candidate(observation, decision)

    def graph(observer, parameters):
        nodes = tuple(Node(page, page, 'tap', 'Continue', target='target',
                           review=review and page != 'third', next=('done',)) for page in pages)
        finish = Node('done', 'done', 'finish', 'Result verified', target='target')
        return NavigationGraph(observer, (*nodes, finish), pages, id='fixed-test')

    ui = ChangingUI('first')
    result, planner, _ = run_fixed(tmp_path, ui, graph, max_steps=max_steps, max_replans=0)
    assert planner.calls == 0
    if expected == 'completed':
        assert result['status'] == 'completed', result['reason']
        assert ui.actions == ['third']
    else:
        assert result['status'] == 'stopped' and expected in result['reason']
        assert not ui.actions
    assert result['replans'] == (1 if final_scene == 'recovery' else 0)


def test_scene_completion_requires_current_spatial_evidence_from_the_same_provider_and_display():
    ui = LocalUI('done')
    observer = MemoryObserver(ui)
    graph = GraphWorkflow(observer, (Node('done', None, 'finish', 'Result verified',
        when=lambda _, obs: obs.scene_id == 'done'),), ('done',), id='fixed-test')
    observation = observer.observe(ui.screenshot())
    assert graph.propose(observation).move.action == 'stop'

    evidence = observation.element('target').evidence
    observed = observation.model_copy(update={'evidence': evidence, 'elements': []})
    decision = graph.propose(observed)
    assert decision.move.action == 'finish'
    with pytest.raises(WorkflowViolation):
        graph.validate_candidate(observation, decision)
    with pytest.raises(WorkflowViolation):
        graph.validate_candidate(observed.model_copy(update={'observer_id': 'another'}), decision)
    resized = observed.frame.model_copy(update={'width': observed.frame.width + 1})
    with pytest.raises(WorkflowViolation):
        graph.validate_candidate(observed.model_copy(update={'frame': resized}), decision)


class RecoveryPlanner:
    def __init__(self, *, wait_scenes=(), changed_outcome='observed'):
        self.wait_scenes = wait_scenes
        self.changed_outcome = changed_outcome
        self.scenes = []

    def plan_task(self, screen, context, timeout):
        assert context['workflow_recovery']['navigation_only']
        scene = context['observation']['scene_id']
        previous = self.scenes[-1] if self.scenes else None
        self.scenes.append(scene)
        pending = context['autonomy']['pending_action']
        waiting = scene in self.wait_scenes
        decision = GoalDecision(
            move={'action': 'wait', 'args': {'seconds': 1.0}} if waiting else
                 {'action': 'tap', 'args': {'x': 80, 'y': 80}},
            target='' if waiting else scene,
            target_bounds=None if waiting else dict(left=40, top=40, right=119, bottom=119),
            reason='Continue navigation to the home screen', observation=scene, confidence=.99, risks=[],
            completion_evidence='', operation='observe' if waiting else 'navigation', cost=empty_claim(),
            plan=None if context['autonomy']['plan'] else PlanProposal(subgoals=[Subgoal(
                id='recover', goal='Recover home', expected_evidence='Home')], active_subgoal='recover',
                revision_reason='Recover fixed workflow'),
            previous_effect=EffectAssessment(action_id=pending['id'] if pending else None,
                outcome=('no_effect' if scene == previous else self.changed_outcome) if pending else 'none',
                subgoal_complete=False, evidence=f'Current scene: {scene}' if pending else ''),
            expected_effect='The next navigation screen appears')
        return Reply(decision.model_dump_json(), 0, {})


def test_recovery_counts_stalls_across_loading_stale_candidate_and_stacked_overlays(tmp_path):
    class StartupUI(LocalUI):
        promo_visible = False

        def screenshot(self):
            if self.scene == 'promotion':
                if self.promo_visible:
                    self.scene = 'tavern'
                self.promo_visible = True
            return super().screenshot()

        def tap(self, x, y):
            self.actions.append(self.scene)
            self.scene = {'title': 'loading', 'tavern': 'first-popup', 'first-popup': 'second-popup',
                          'second-popup': 'home', 'home': 'done'}[self.scene]

        def wait(self, seconds):
            if seconds > 0 and self.scene == 'loading':
                self.scene = 'promotion'

    ui = StartupUI('title')
    planner = RecoveryPlanner(wait_scenes={'loading'})
    result, _, guard = run_fixed(tmp_path, ui, recovery_graph, planner=planner, max_replans=1)
    assert result['status'] == 'completed', result['reason']
    assert planner.scenes == ['title', 'loading', 'promotion', 'tavern', 'first-popup', 'second-popup']
    assert ui.actions == ['title', 'tavern', 'first-popup', 'second-popup', 'home']
    assert result['replans'] == 1 and guard.phases == ['completion_evidence']
    assert all(row['outcome'] == 'observed' for row in result['autonomy']['journal'])


@pytest.mark.parametrize('changed_scene, outcome', [('same-page', 'no_effect'), ('unexpected-page', 'unexpected')])
def test_recovery_settles_last_navigation_without_granting_another_input(tmp_path, changed_scene, outcome):
    class StalledUI(LocalUI):
        def tap(self, x, y):
            self.actions.append(self.scene)
            self.scene = changed_scene

    ui = StalledUI('same-page')
    planner = RecoveryPlanner(changed_outcome='unexpected')
    result, _, _ = run_fixed(tmp_path, ui, recovery_graph, planner=planner, max_replans=0)
    assert 'recovery budget exhausted without progress' in result['reason']
    assert planner.scenes == ['same-page', changed_scene]
    assert ui.actions == ['same-page']
    assert result['autonomy']['journal'][0]['outcome'] == outcome
    assert result['autonomy']['pending_action'] is None


def test_repeated_waits_with_animated_frames_exhaust_recovery(tmp_path):
    ui = LocalUI('loading')
    planner = RecoveryPlanner(wait_scenes={'loading'})
    result, _, _ = run_fixed(tmp_path, ui, recovery_graph, planner=planner, max_replans=1)
    assert 'recovery budget exhausted without progress' in result['reason']
    assert planner.scenes == ['loading', 'loading']
    assert not ui.actions


@pytest.mark.parametrize('start,actions,model_calls', [('popup', ['popup', 'home'], 0),
                                                      ('recovery', ['recovery', 'home'], 1)])
def test_local_subflow_and_model_recovery_use_the_same_input_journal(tmp_path, start, actions, model_calls):
    def graph(observer, parameters):
        return GraphWorkflow(observer, (
            Node('call', 'popup', 'call', 'Dismiss known overlay', overlays=('present',),
                 subflow=('close',), next=('apply',)),
            Node('close', 'popup', 'back', 'Close overlay', overlays=('present',), next=('returned',)),
            Node('returned', 'home', 'return', 'Home visible'),
            Node('apply', 'home', 'tap', 'Apply preference', target='target', next=('done',)),
            Node('done', 'done', 'finish', 'Preference visibly applied', target='target'),
        ), ('call', 'apply'), id='fixed-test')

    ui = LocalUI(start)
    result, planner, guard = run_fixed(tmp_path, ui, graph)
    assert result['status'] == 'completed', result['reason']
    assert ui.actions == actions
    assert planner.calls == model_calls and guard.phases == ['completion_evidence']
    journal = result['autonomy']['journal']
    assert [row['id'] for row in journal] == ['action-1', 'action-2']
    assert all(row['outcome'] == 'observed' for row in journal)
    assert result['autonomy']['plan_revisions'] == model_calls
    assert result['workflow']['subflow_depth'] == 0


def test_explicit_handoff_resumes_fixed_swipe_from_the_same_goal(tmp_path):
    class PagedUI(LocalUI):
        def tap(self, x, y):
            assert 40 <= x < 120 and 40 <= y < 120
            self.actions.append(self.scene)
            self.scene = {'home': 'checking', 'checking': 'list'}[self.scene]

        def swipe(self, x1, y1, x2, y2, duration):
            assert (x1, y1, x2, y2, duration) == (80, 103, 80, 56, 400)
            self.actions.append('swipe')
            self.scene = 'done'

    def graph(observer, parameters):
        return GraphWorkflow(observer, (
            Node('open', 'home', 'tap', 'Open a list', target='target', next=('check',)),
            Node('check', 'checking', 'handoff', 'Find the list', next=('scroll',)),
            Node('scroll', 'list', 'swipe', 'Scroll within the observed list', target='target',
                 swipe=SwipeInTarget(start=(.5, .8), end=(.5, .2)), next=('done',)),
            Node('done', 'done', 'finish', 'Result verified', target='target'),
        ), ('open',), id='fixed-test')

    ui = PagedUI('home')
    result, planner, guard = run_fixed(tmp_path, ui, graph, planner=Planner(
        navigation_only=False, target='checking', prior_inputs=1))
    assert result['status'] == 'completed', result['reason']
    assert ui.actions == ['home', 'checking', 'swipe']
    assert planner.calls == 1 and guard.phases == ['completion_evidence']
    journal = result['autonomy']['journal']
    assert [row.get('origin') for row in journal] == ['workflow', None, 'workflow']
    assert all(row['outcome'] == 'observed' for row in journal)


class ResourceGraph(GraphWorkflow):
    def goal_fields(self, decision, observation):
        if self.node and self.node.resource:
            return dict(operation='consume', cost=dict(capability='once', units=1,
                resources=[dict(resource='credits', amount=1)], requires_receipt=True, evidence=observation.scene_id))
        return super().goal_fields(decision, observation)


def resource_graph(observer, parameters, *, commit_key='one-operation'):
    return ResourceGraph(observer, (
        Node('prepare', 'available', 'tap', 'Open confirmation', target='target',
             next=('commit',), resource=ResourceStage('prepare', 'one-operation'), expected='Confirmation shown'),
        Node('commit', 'confirm', 'tap', 'Commit authorized operation', target='target',
             next=('done',), resource=ResourceStage('commit', commit_key), expected='Operation result shown'),
        Node('done', 'done', 'finish', 'Result verified', target='target'),
    ), ('prepare',), id='fixed-test')


@pytest.mark.parametrize('mode', ['ok', 'missing_receipt', 'input_unknown'])
def test_two_inputs_reserve_one_transaction_and_only_result_settles(tmp_path, mode):
    ui = LocalUI('available', commit=mode)
    result, planner, guard = run_fixed(tmp_path, ui, resource_graph, resource=True)
    assert planner.calls == 0 and ui.actions == ['available', 'confirm']
    ledger = result['autonomy']
    assert ledger['attempted'] == {'once': 1} and ledger['spent'] == {'credits': 1}
    assert ledger['journal'][0]['resource_stage'] == dict(id='action-1', key='one-operation', phase='prepare')
    assert ledger['journal'][1]['resource_stage'] == dict(id='action-1', key='one-operation', phase='commit')
    assert guard.phases[:3] == ['resource_preconditions', 'resource_receipt', 'resource_preconditions']
    if mode == 'ok':
        assert result['status'] == 'completed', result['reason']
        assert ledger['observed'] == {'once': 1} and ledger['resource_transaction'] is None
        assert guard.phases[3:] == ['resource_receipt', 'completion_evidence']
    else:
        assert result['status'] == 'stopped', result['reason']
        assert ledger['observed'] == {} and ledger['resource_transaction']['state'] == 'submitting'
        assert ledger['pending_action']['id'] == 'action-2'
        assert guard.phases[3:] == []
        if mode == 'input_unknown':
            assert ledger['pending_action']['dispatch_status'] == 'unknown'
        else:
            assert 'will not be replayed' in result['reason']


def test_confirmation_of_a_different_scope_cannot_use_the_reservation(tmp_path):
    ui = LocalUI('available')
    result, planner, guard = run_fixed(tmp_path, ui, lambda observer, parameters: resource_graph(
        observer, parameters, commit_key='another-operation'), resource=True)
    assert result['status'] == 'stopped'
    assert 'does not match the active resource reservation' in result['reason']
    assert ui.actions == ['available'] and planner.calls == 0
    assert guard.phases == ['resource_preconditions', 'resource_receipt']
    assert result['autonomy']['pending_action'] is None
    assert result['autonomy']['resource_transaction']['state'] == 'ready'


def observed_home_target(observer, *, shift=0, source='ocr', producer='fixture', label='Apply'):
    screen = observer.ui.screenshot()
    observation = observer.observe(screen)
    target = observation.element('target')
    bounds = target.bounds.model_copy(update={
        'left': target.bounds.left + shift, 'right': target.bounds.right + shift})
    evidence = Evidence(source=source, producer=producer, detail=label, region=bounds,
                        frame_fingerprint=screen.fingerprint)
    target = target.model_copy(update={'bounds': bounds, 'evidence': [evidence]})
    return observation.model_copy(update={'elements': [target]})


@pytest.mark.parametrize('source', ['ocr', 'template', 'image'])
def test_fixed_tap_keeps_original_point_after_small_visual_drift(source):
    observer = MemoryObserver(LocalUI('home'))
    flow = recovery_graph(observer, {})
    decision = flow.propose(observed_home_target(observer, source=source))
    point = decision.move.args
    assert (point.x, point.y) == (79, 79)
    current = observed_home_target(observer, shift=2, source=source)
    assert current.element('target').bounds.center != (point.x, point.y)
    flow.validate_candidate(current, decision)


@pytest.mark.parametrize('before_source, after_source, after_producer, after_label', [
    ('ui_tree', 'ui_tree', 'fixture', 'Apply'),
    ('vision', 'vision', 'fixture', 'Apply'),
    ('ocr', 'template', 'fixture', 'Apply'),
    ('ocr', 'ocr', 'another-reader', 'Apply'),
    ('ocr', 'ocr', 'fixture', 'Cancel'),
])
def test_fixed_tap_rejects_drift_without_matching_visual_anchor(
        before_source, after_source, after_producer, after_label):
    observer = MemoryObserver(LocalUI('home'))
    flow = recovery_graph(observer, {})
    decision = flow.propose(observed_home_target(observer, source=before_source))
    current = observed_home_target(observer, shift=1, source=after_source,
                                   producer=after_producer, label=after_label)
    with pytest.raises(WorkflowViolation):
        flow.validate_candidate(current, decision)


def test_fixed_tap_rejects_a_new_control_covering_the_original_input():
    observer = MemoryObserver(LocalUI('home'))
    flow = recovery_graph(observer, {})
    decision = flow.propose(observed_home_target(observer))
    current = observed_home_target(observer, shift=1)
    flow.validate_candidate(current, decision)
    target = current.element('target')
    bounds = Box(left=73, top=73, right=88, bottom=88)
    cancel = target.model_copy(update={'id': 'cancel', 'key': 'cancel', 'name': 'Cancel', 'bounds': bounds,
        'evidence': [target.evidence[0].model_copy(update={'detail': 'Cancel', 'region': bounds})]})
    with pytest.raises(WorkflowViolation):
        flow.validate_candidate(current.model_copy(update={'elements': [target, cancel]}), decision)


def test_fixed_tap_rejects_point_on_the_shifted_targets_edge_and_forged_original_bounds():
    observer = MemoryObserver(LocalUI('home'))
    flow = recovery_graph(observer, {})
    decision = flow.propose(observed_home_target(observer))
    current = observed_home_target(observer, shift=1)
    target = current.element('target')
    # The point is still inside both rectangles, but exactly on the new left edge.
    edge_args = decision.move.args.model_copy(update={'x': target.bounds.left})
    edge_tap = decision.move.model_copy(update={'args': edge_args})
    with pytest.raises(WorkflowViolation):
        flow.validate_candidate(current, decision.model_copy(update={'move': edge_tap}))
    # Matching the new rectangle cannot make a forged proposal match its original observation.
    forged = decision.target_bounds.model_copy(update={'left': target.bounds.left, 'right': target.bounds.right - 1})
    with pytest.raises(WorkflowViolation):
        flow.validate_candidate(current, decision.model_copy(update={'target_bounds': forged}))


def test_fixed_swipe_requires_the_second_endpoint_to_survive_the_shift():
    observer = MemoryObserver(LocalUI('home'))
    flow = GraphWorkflow(observer, (
        Node('scroll', 'home', 'swipe', 'Scroll inside the list', target='target',
             swipe=SwipeInTarget((.5, .5), (0, .5)), next=('done',)),
        Node('done', 'done', 'finish', 'Result verified', target='target'),
    ), ('scroll',), id='fixed-test')
    decision = flow.propose(observed_home_target(observer))
    flow.validate_candidate(observed_home_target(observer), decision)
    current = observed_home_target(observer, shift=1)
    args = decision.move.args
    assert args.x2 < current.element('target').bounds.left < args.x1
    with pytest.raises(WorkflowViolation):
        flow.validate_candidate(current, decision)
