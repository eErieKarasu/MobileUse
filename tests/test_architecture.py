import ast
import json
from pathlib import Path
import subprocess
import sys

import pytest

from core.contracts import ActionClaim, CapabilityGrant, ResourceAmount, ResourceLimit, TaskContract
from core.planning import EffectAssessment
from examples.generic_goal import MemoryUI, ScriptedGuard, ScriptedPlanner, MemoryObserver, build_project, run
from runtime.application import generic_adapter
from runtime.session import GoalSession, SessionViolation
from settings import Settings, Limits
from tasks.runner import run_tasks

ROOT = Path(__file__).resolve().parents[1]


def test_generic_layers_do_not_import_application_adapters():
    for folder in ['core', 'runtime', 'models', 'mobile', 'perception']:
        for path in (ROOT/folder).glob('*.py'):
            tree = ast.parse(path.read_text())
            imports = [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
            imports += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
            assert not any(v and (v.startswith(('games.', 'app_automation.apps.')) or v in {'tasks.autonomy', 'safety.policy'})
                           for v in imports), str(path)


def test_generic_goal_runs_with_browndust_adapter_unavailable(tmp_path):
    script = '''
import importlib.abc, sys
class BlockGame(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith(('games.browndust2', 'app_automation.apps.browndust2', 'phone_agent', 'remote_mirror')) or fullname in {'tasks.autonomy','safety.policy'}:
            raise AssertionError('Game dependency loaded: '+fullname)
sys.meta_path.insert(0,BlockGame())
from pathlib import Path
from examples.generic_goal import run
result,ui,guard=run(Path(sys.argv[1]), goal='A goal absent from task aliases')
assert result['status']=='completed', result
assert len(ui.actions)==1 and ui.closed
assert 'games.browndust2' not in sys.modules
'''
    result = subprocess.run([sys.executable, '-c', script, str(tmp_path/'isolated')],
                            cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_phone_turn_dispatch_is_independent_of_installed_apps_and_mirror():
    script = '''
import importlib.abc, sys
class BlockOtherFeatures(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'games', 'app_automation', 'remote_mirror', 'dashboard'}:
            raise AssertionError('Unrelated feature loaded: ' + fullname)
sys.meta_path.insert(0, BlockOtherFeatures())
from phone_agent.conversation import ChatManager
from phone_agent.loop import ChatControl, ChatHalted, PhoneChat
from settings import Settings
from tasks.runner import run_tasks
control = ChatControl()
control.request_stop()
try:
    run_tasks(None, None, None, Settings(), phone_chat=PhoneChat('查看当前屏幕', [], control, print))
except ChatHalted:
    pass
else:
    raise AssertionError('Pending cancellation was lost during dispatch')
'''
    result = subprocess.run([sys.executable, '-c', script], cwd=ROOT, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_legacy_app_imports_share_the_registered_implementation():
    from app_automation.apps.browndust2 import gacha as current_gacha
    from app_automation.apps.browndust2.catalog import SELECTION_TASK_IDS
    from app_automation.config import GameConfig as CurrentConfig
    from dashboard import catalog, launcher
    from games.base import GameConfig
    from games.browndust2 import gacha

    assert gacha is current_gacha
    assert GameConfig is CurrentConfig
    assert catalog.SELECTION_TASK_IDS is launcher.SELECTION_TASK_IDS is SELECTION_TASK_IDS


def test_animated_target_background_needs_no_navigation_review(tmp_path):
    result, ui, guard = run(tmp_path)
    assert result['status'] == 'completed' and len(ui.actions) == 1 and ui.closed
    assert guard.phases == ['completion_evidence']
    assert result['api_calls'] == 3  # two observations/decisions and completion evidence
    events = [json.loads(s) for s in (Path(result['log_dir'])/'actions.jsonl').read_text().splitlines()]
    assert any(e['event']=='screen_recheck' and e['verification']=='geometry_and_foreground' for e in events)
    assert result['autonomy']['journal'][0]['outcome']=='observed'


@pytest.mark.parametrize('fault', ['popup', 'no_effect'])
def test_current_action_preconditions_and_progress_control_input(tmp_path, fault):
    result, ui, guard = run(tmp_path, ui=MemoryUI(fault=fault))
    assert result['status']=='stopped'
    assert len(ui.actions) == (2 if fault=='no_effect' else 0)
    assert result['autonomy']['completion_outcome'] is None


def test_moved_target_is_replanned_and_relocated_before_input(tmp_path):
    result, ui, guard = run(tmp_path, ui=MemoryUI(fault='moved'))
    assert result['status']=='completed' and result['replans']==1
    assert ui.actions==[(459,404)]  # Newly observed target, not the stale original point.


def test_targetless_navigation_can_be_revalidated_on_an_animated_scene(tmp_path):
    class BackUI(MemoryUI):
        def back(self):
            self.actions.append('back'); self.done=True
    class BackPlanner(ScriptedPlanner):
        def plan_task(self, *args):
            reply=super().plan_task(*args); value=json.loads(reply.raw)
            if value['move']['action']=='tap':
                value['move']={'action':'back','args':{}};value['target_bounds']=None
            reply.raw=json.dumps(value);return reply
    class BackGuard(ScriptedGuard):
        def review(self, screen, decision, context, timeout):
            reply=super().review(screen,decision,context,timeout);value=json.loads(reply.raw)
            if decision.move.action=='back':
                value.update(allow=True,screen_safe=True,target_safe=True,target_unchanged=True,background_only_change=True)
            reply.raw=json.dumps(value);return reply
    ui=BackUI();game=build_project(tmp_path)
    result=run_tasks(ui,BackPlanner(),BackGuard(),Settings(limits=Limits(settle_seconds=0)),game,'preferences',
        tmp_path/'logs',project_root=tmp_path,autonomous_request=TaskContract(goal='Return to saved preference'),
        observer=MemoryObserver(ui))[0]
    assert result['status']=='completed' and ui.actions==['back']


@pytest.mark.parametrize('bad_candidate', [False, True])
def test_observed_past_effect_survives_rejected_next_action(tmp_path, bad_candidate):
    class RejectCompletion(ScriptedGuard):
        def review(self, screen, decision, context, timeout):
            reply = super().review(screen, decision, context, timeout)
            if decision.move.action=='finish':
                data = json.loads(reply.raw); data['allow']=False
                reply.raw=json.dumps(data)
            return reply
    class BadNext(ScriptedPlanner):
        def plan_task(self, screen, context, timeout):
            reply=super().plan_task(screen, context, timeout)
            data=json.loads(reply.raw)
            if bad_candidate and data['move']['action']=='finish':
                data['confidence']=0.1
            reply.raw=json.dumps(data)
            return reply
    ui = MemoryUI(animate=False)
    game = build_project(tmp_path)
    result = run_tasks(ui, BadNext(), RejectCompletion(), Settings(limits=Limits(settle_seconds=0)),
        game, 'preferences', tmp_path/'logs', project_root=tmp_path,
        autonomous_request=TaskContract(goal='Apply preference'), observer=MemoryObserver(ui))[0]
    assert result['status']=='stopped' and len(ui.actions)==1
    assert result['autonomy']['journal'][0]['outcome']=='observed'
    assert result['autonomy']['pending_action'] is None


def test_resource_ledger_is_generic_and_reserves_before_input():
    contract = TaskContract(goal='Use one authorized service operation',
        resources=[ResourceLimit(resource='credits', maximum=2)],
        capabilities=[CapabilityGrant(capability='service_operation', maximum=1)])
    adapter = generic_adapter(contract)
    session = adapter.session
    claim = ActionClaim(capability='service_operation', units=1,
        resources=[ResourceAmount(resource='credits', amount=2)], requires_receipt=True, evidence='Current cost 2')
    ui = MemoryUI(animate=False); screen=ui.screenshot()
    turn = json.loads(ScriptedPlanner().plan_task(screen, {'observation':MemoryObserver(ui).observe(screen).model_dump(),
        'autonomy':session.context()},10).raw)
    from core.contracts import GoalDecision
    turn = GoalDecision.model_validate({**turn, 'cost':claim.model_dump()})
    session.propose(turn); session.before_dispatch(turn, screen.fingerprint); session.input_unknown()
    assert session.attempted == {'service_operation':1} and session.spent=={'credits':2}
    assert session.pending['outcome']=='unknown'
    with pytest.raises(SessionViolation):
        session.before_dispatch(turn, screen.fingerprint)
    with pytest.raises(SessionViolation):
        session.validate_claim(claim)
    unknown=claim.model_copy(update={'resources':[ResourceAmount(resource='credits',amount=None)]})
    with pytest.raises(SessionViolation):
        generic_adapter(contract).session.validate_claim(unknown)


def test_plan_wording_and_active_subgoal_do_not_consume_route_budget():
    from core.planning import PlanProposal, Subgoal
    ui=MemoryUI(); screen=ui.screenshot(); session=generic_adapter(TaskContract(goal='Apply preference',max_plan_revisions=1)).session
    from core.contracts import GoalDecision
    turn=GoalDecision.model_validate_json(ScriptedPlanner().plan_task(screen, {
        'observation':MemoryObserver(ui).observe(screen).model_dump(),'autonomy':session.context()},10).raw)
    session.propose(turn)
    session.propose(turn.model_copy(update={'plan':turn.plan.model_copy(update={'revision_reason':'Reworded explanation'})}))
    assert session.revisions==1


def test_steps_reuse_host_plan_without_retransmitting_definitions(tmp_path):
    class ReusePlanner(ScriptedPlanner):
        def plan_task(self, screen, context, timeout):
            reply=super().plan_task(screen,context,timeout)
            if context['autonomy']['plan'] is not None:
                data=json.loads(reply.raw);data['plan']=None;reply.raw=json.dumps(data)
            return reply
    ui=MemoryUI(animate=False);game=build_project(tmp_path)
    result=run_tasks(ui,ReusePlanner(),ScriptedGuard(),Settings(limits=Limits(settle_seconds=0)),game,'preferences',
        tmp_path/'logs',project_root=tmp_path,autonomous_request=TaskContract(goal='Apply preference'),
        observer=MemoryObserver(ui))[0]
    assert result['status']=='completed' and result['autonomy']['plan_revisions']==1


def test_initial_action_cannot_reuse_a_nonexistent_plan():
    from core.contracts import GoalDecision
    ui=MemoryUI();screen=ui.screenshot();session=generic_adapter(TaskContract(goal='Apply preference')).session
    turn=GoalDecision.model_validate_json(ScriptedPlanner().plan_task(screen,{
        'observation':MemoryObserver(ui).observe(screen).model_dump(),'autonomy':session.context()},10).raw)
    with pytest.raises(SessionViolation,match='initial plan'):
        session.propose(turn.model_copy(update={'plan':None}))


def test_request_mutation_cannot_expand_effective_authorization():
    contract=TaskContract(goal='Apply preference',capabilities=[CapabilityGrant(capability='bounded',maximum=1)])
    session=generic_adapter(contract).session
    contract.capabilities[0].maximum=100
    assert session.request.capabilities[0].maximum==1
