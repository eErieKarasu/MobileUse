"""Behavioral regressions for the single-decision goal loop (offline only)."""
import json
from pathlib import Path

import pytest

from core.contracts import TaskContract
from examples.generic_goal import MemoryUI, MemoryObserver, ScriptedPlanner, ScriptedGuard, build_project
from app_automation.apps.browndust2.resource_gate import review_reason
from perception.observation import FrameInfo, PixelObserver
from perception.text import TextResult, TextSpan
from perception.types import Box
from core.settings import Settings, Limits
from tasks.runner import run_tasks


def execute_goal(tmp_path, planner, *, ui=None, guard=None, **limits):
    ui = ui or MemoryUI(animate=False)
    result = run_tasks(ui, planner, guard or ScriptedGuard(),
        Settings(limits=Limits(settle_seconds=0, **limits)), build_project(tmp_path),
        'preferences', tmp_path/'logs', project_root=tmp_path,
        autonomous_request=TaskContract(goal='Apply preference'), observer=MemoryObserver(ui))[0]
    events = [json.loads(s) for s in (Path(result['log_dir'])/'actions.jsonl').read_text().splitlines()]
    return result, ui, events


def test_bad_coordinates_return_feedback_and_are_corrected_without_a_second_input(tmp_path):
    class Planner(ScriptedPlanner):
        calls = 0
        def plan_task(self, screen, context, timeout):
            reply = super().plan_task(screen, context, timeout)
            self.calls += 1
            if self.calls == 1:
                data = json.loads(reply.raw)
                data['move']['args']['x'] = 700  # outside its actual target box
                reply.raw = json.dumps(data)
            elif self.calls == 2:
                assert 'candidate_feedback' in context
                assert context['autonomy']['journal'] == []
            return reply
    result, ui, events = execute_goal(tmp_path, Planner())
    assert result['status'] == 'completed' and result['replans'] == 1 and len(ui.actions) == 1
    assert [e['phase'] for e in events if e['event']=='api_start'] == ['planner','planner','planner','guard']


def test_expired_decision_is_discarded_without_replaying_input(tmp_path):
    from dataclasses import replace
    class OldOnce(MemoryUI):
        def screenshot(self):
            screen = super().screenshot()
            return replace(screen, captured_at=screen.captured_at-1000) if self.captures==1 else screen
    result, ui, events = execute_goal(tmp_path, ScriptedPlanner(), ui=OldOnce(animate=False))
    assert result['status']=='completed' and result['replans']==1 and len(ui.actions)==1
    assert any(e['event']=='replan' and 'expired' in e['reason'] for e in events)


@pytest.mark.parametrize('visible', ['免费 1 次', 'Draw x1 | tickets 1', '购买 300 钻石', '领取奖励'])
def test_local_economic_evidence_requires_review_even_when_model_says_navigation(visible):
    ui = MemoryUI(animate=False); screen = ui.screenshot()
    context = dict(observation=MemoryObserver(ui).observe(screen).model_dump(),
                   autonomy={'pending_action':None})
    from core.contracts import GoalDecision
    turn = GoalDecision.model_validate_json(ScriptedPlanner().plan_task(screen, context, 10).raw)
    observation = PixelObserver().observe(screen)
    text = TextResult(frame=FrameInfo.from_screen(screen), producer='offline-text', elapsed_ms=0,
        spans=[TextSpan(text=visible, score=.99, bounds=Box(left=170,top=370,right=520,bottom=420))])
    assert review_reason(turn, observation, text)


def test_unreadable_game_context_cannot_silently_become_unreviewed_navigation():
    ui = MemoryUI(animate=False); screen = ui.screenshot()
    from core.contracts import GoalDecision
    turn = GoalDecision.model_validate_json(ScriptedPlanner().plan_task(screen,
        dict(observation=MemoryObserver(ui).observe(screen).model_dump(),autonomy={'pending_action':None}),10).raw)
    assert review_reason(turn, PixelObserver().observe(screen), None) == 'unreadable_resource_context'
    assert review_reason(turn, MemoryObserver(ui).observe(screen), None) is None


def test_planner_alone_cannot_settle_a_pending_resource_receipt():
    from tests.test_react_state import resource_session, effect
    from runtime.session import SessionViolation
    session, _ = resource_session()
    before = session.result()
    with pytest.raises(SessionViolation, match='Resource receipts'):
        session.commit_observation(effect('action-1','observed'), 'new-frame')
    assert session.result() == before


def test_popup_title_in_target_description_is_not_a_button_text_anchor():
    from runtime.preconditions import check_navigation
    from core.contracts import GoalDecision
    ui=MemoryUI(animate=False); screen=ui.screenshot()
    turn=GoalDecision.model_validate_json(ScriptedPlanner().plan_task(screen,
        dict(observation=MemoryObserver(ui).observe(screen).model_dump(),autonomy={'pending_action':None}),10).raw)
    turn=turn.model_copy(update={'target':'公告弹窗右上角关闭叉号按钮'})
    observation=PixelObserver().observe(screen)
    text=TextResult(frame=FrameInfo.from_screen(screen),producer='offline-title',elapsed_ms=0,
        spans=[TextSpan(text='公告',score=.99,bounds=Box(left=20,top=20,right=120,bottom=60))])
    check_navigation(turn,observation,observation,text,text)


def test_exact_button_label_elsewhere_still_rejects_wrong_position():
    from runtime.preconditions import check_navigation
    from runtime.targeting import TargetingError
    from core.contracts import GoalDecision
    ui=MemoryUI(animate=False);screen=ui.screenshot()
    turn=GoalDecision.model_validate_json(ScriptedPlanner().plan_task(screen,
        dict(observation=MemoryObserver(ui).observe(screen).model_dump(),autonomy={'pending_action':None}),10).raw)
    turn=turn.model_copy(update={'target':'关闭'})
    observation=PixelObserver().observe(screen)
    text=TextResult(frame=FrameInfo.from_screen(screen),producer='offline-label',elapsed_ms=0,
        spans=[TextSpan(text='关闭',score=.99,bounds=Box(left=20,top=20,right=120,bottom=60))])
    with pytest.raises(TargetingError,match='text anchor'):
        check_navigation(turn,observation,observation,text,text)


@pytest.mark.parametrize('recheck', [
    {},
    {'scene_status': 'unknown'},
    {'scene_status': 'ambiguous'},
    {'overlay_state': 'unknown'},
])
def test_navigation_ocr_drift_requires_the_previously_verified_page_and_overlay(tmp_path, monkeypatch, recheck):
    observe = MemoryObserver.observe

    def observe_ocr(self, screen):
        observation = observe(self, screen)
        element = observation.elements[0]
        if element.role != 'button':
            return observation
        bounds = element.bounds
        if self.ui.captures == 2:
            bounds = bounds.model_copy(update={'left': bounds.left + 2, 'right': bounds.right + 2})
        evidence = element.evidence[0].model_copy(update={
            'source': 'ocr', 'producer': 'test-ocr', 'detail': element.text, 'region': bounds, 'score': .99})
        element = element.model_copy(update={'bounds': bounds, 'evidence': [evidence]})
        updates = recheck if self.ui.captures == 2 else {}
        return observation.model_copy(update={'elements': [element], **updates})

    monkeypatch.setattr(MemoryObserver, 'observe', observe_ocr)
    result, ui, _ = execute_goal(tmp_path, ScriptedPlanner(), max_replans=0)
    if recheck:
        assert result['status'] == 'stopped' and 'could no longer be verified' in result['reason']
        assert ui.actions == []
    else:
        assert result['status'] == 'completed' and result['replans'] == 0
        assert ui.actions == [(359, 404)]


@pytest.mark.parametrize('changed_frame', ['reference', 'latest'])
@pytest.mark.parametrize('fault', ['overlap', 'uncertain', 'provider', 'missing'])
def test_navigation_requires_unambiguous_control_in_both_frames(changed_frame, fault):
    from core.contracts import GoalDecision
    from perception.observation import ObservationUncertainty
    from runtime.preconditions import check_navigation
    from runtime.targeting import TargetingError

    ui = MemoryUI()
    screen = ui.screenshot()
    observation = MemoryObserver(ui).observe(screen)
    context = dict(observation=observation.model_dump(), autonomy={'pending_action': None})
    turn = GoalDecision.model_validate_json(ScriptedPlanner().plan_task(screen, context, 10).raw)
    element = observation.elements[0]
    if fault == 'overlap':
        other = element.model_copy(update={'key': 'overlay-icon', 'id': 'overlay-icon', 'role': 'icon'})
        changed = observation.model_copy(update={'elements': [element, other]})
    elif fault == 'uncertain':
        uncertainty = ObservationUncertainty(scope='element', aspect='identity', element_key=element.key,
                                             region=None, detail='Multiple labels match')
        changed = observation.model_copy(update={'uncertainty_items': [uncertainty]})
    elif fault == 'provider':
        changed = observation.model_copy(update={'observer_id': 'different-provider'})
    else:
        changed = observation.model_copy(update={'elements': []})

    reference, latest = (changed, observation) if changed_frame == 'reference' else (observation, changed)
    with pytest.raises(TargetingError):
        check_navigation(turn, reference, latest)


@pytest.mark.parametrize('change',['animation','price','count','missing','low_confidence_only'])
def test_reviewed_resource_continuity_preserves_costs_and_rejects_weak_evidence(change):
    from runtime.preconditions import reviewed_text_continuity
    from runtime.targeting import TargetingError
    ui=MemoryUI(animate=False);s=ui.screenshot()
    def text(price='免费1次',score=1.0):
        return TextResult(frame=FrameInfo.from_screen(s),producer='offline-target',elapsed_ms=0,spans=[
            TextSpan(text='抽1次',score=score,bounds=Box(left=170,top=370,right=260,bottom=400)),
            TextSpan(text=price,score=.3,bounds=Box(left=170,top=405,right=260,bottom=435))])
    old=text();new=text('•免费1次。')
    if change=='price':new=text('钻石300')
    elif change=='count':new=text('免费0次')
    elif change=='missing':new=new.model_copy(update={'spans':new.spans[:1]})
    elif change=='low_confidence_only':old=new=text(score=.3)
    if change=='animation':
        assert reviewed_text_continuity(old,new,'当前抽1次按钮为免费1次')==dict(labels=['抽1次','免费1次'],anchor_verified=True)
    elif change=='low_confidence_only':
        assert not reviewed_text_continuity(old,new,'当前抽1次按钮为免费1次')['anchor_verified']
    else:
        with pytest.raises(TargetingError):reviewed_text_continuity(old,new,'当前抽1次按钮为免费1次')
