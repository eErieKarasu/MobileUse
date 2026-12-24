"""Pending batch recovery can navigate, but can never submit or leave results."""
from copy import deepcopy

import pytest

from app_automation.apps.browndust2.gacha_batch import BATCH_CONFIRM, BATCH_RESULT, BatchGachaObserver
from app_automation.apps.browndust2.gacha_perception import CONFIRM_FREE, UNVERIFIED_CONFIRMATION
from app_automation.apps.browndust2.gacha_recovery import RecoveryNavigator
from perception.observation import FrameInfo, ScreenObservation
from tasks.workflow import WorkflowViolation
from test_browndust_batch_gacha import BatchUI, LifecycleUI, run
from test_browndust_startup import make_screen


def startup_observation(ui, phase):
    screen, spans = make_screen(phase)
    ui.text[screen.fingerprint] = spans
    return BatchGachaObserver(ui).observe(screen)


def current(ui):
    screen = ui.screenshot()
    return BatchGachaObserver(ui).observe(screen)


def dispatch(nav, observation, decision):
    nav.validate_candidate(observation, decision)
    nav.before_dispatch(decision, observation.frame.fingerprint)
    snapshot = nav.snapshot()
    assert snapshot['pending']['dispatch_status'] == 'requested'
    nav.action_executed(decision)


def test_recovery_routes_from_title_through_notices_to_submitted_category():
    ui = LifecycleUI(); ui.phase = 'title'
    nav = RecoveryNavigator(None, 'equipment')
    # First entered category is costume; recovery must only switch to equipment.
    actions = []
    for _ in range(20):
        obs = current(ui)
        decision = nav.step(obs)
        if decision is None:
            break
        assert decision.move.action != 'stop', decision.reason
        if decision.move.action == 'wait':
            ui.wait(1)
            continue
        assert nav.node.id != 'open_batch'
        actions.append(nav.node.id)
        dispatch(nav, obs, decision)
        ui.tap(decision.move.args.x, decision.move.args.y)
    else:
        pytest.fail('Recovery did not return to submitted category')
    assert ui.phase == 'category' and ui.category == 1
    assert not any(action in {'open', 'commit'} for action, _ in ui.inputs)
    assert actions == ['startup_enter', 'startup_home', 'startup_close_move', 'startup_close_casino',
                       'startup_close_bonus', 'startup_close_notice', 'recovery_open_gacha',
                       'recovery_switch_category']
    assert nav.pending is None
    assert all(record['receipt']['status'] == 'observed' for record in nav.journal)


def test_result_is_handed_back_without_a_return_tap():
    ui = BatchUI(); ui.phase = 'result'
    nav = RecoveryNavigator(None, 'costume')
    obs = current(ui)
    assert obs.classified_scene == BATCH_RESULT
    assert nav.step(obs) is None
    assert not nav.journal and not ui.inputs


def test_recovery_does_not_repeat_an_unverified_known_panel_close():
    observation = startup_observation(BatchUI(), 'move')
    nav = RecoveryNavigator(None, 'costume')
    decision = nav.step(observation)
    assert nav.node.id == 'startup_close_move'
    dispatch(nav, observation, decision)
    nav = RecoveryNavigator(None, 'costume').restore(nav.snapshot())
    for _ in range(nav.pending.node.max_waits):
        assert nav.step(observation).move.action == 'wait'
    stopped = nav.step(observation)
    assert stopped.move.action == 'stop' and '未确认原弹窗已关闭' in stopped.reason
    assert len(nav.journal) == 1 and nav.journal[0]['receipt'] is None


def test_resumed_submission_preserves_generic_overlay_and_pending_receipt(tmp_path, monkeypatch):
    from test_browndust_overlay import overlay_frame

    first = run(tmp_path, monkeypatch, BatchUI(fault='interrupt_after_submit'))
    original = first['autonomy']['pending_action']
    assert original['operation'] == 'free_gacha' and original['dispatch_status'] == 'unknown'

    class OverlayUI(BatchUI):
        def screenshot(self):
            screen, spans = overlay_frame()
            self.text[screen.fingerprint] = spans
            return screen

    ui = OverlayUI()
    second = run(tmp_path, monkeypatch, ui, launch=True)
    assert second['status'] == 'stopped' and '保留当前弹窗' in second['reason']
    assert second['autonomy']['pending_action'] == original
    assert second['workflow']['submissions'] == first['workflow']['submissions']
    assert second['workflow']['recovery_navigation']['navigation_journal'] == []
    assert second['executed_actions'] == 0 and not ui.inputs


@pytest.mark.parametrize('scene', [BATCH_CONFIRM, UNVERIFIED_CONFIRMATION, CONFIRM_FREE])
def test_any_confirmation_stops_without_authorizing_a_new_draw(scene):
    ui = BatchUI(); frame = FrameInfo.from_screen(ui.screenshot())
    obs = ScreenObservation(frame=frame, observer_id='test', scene_id=scene,
                            scene_status='known', overlay_state='present')
    nav = RecoveryNavigator(None, 'costume')
    decision = nav.step(obs)
    assert decision.move.action == 'stop'
    assert not nav.journal


def test_unknown_recovery_restores_backoff_and_resets_on_known_page():
    ui = BatchUI(); screen=ui.screenshot()
    obs = ScreenObservation(frame=FrameInfo.from_screen(screen), observer_id='test')
    nav = RecoveryNavigator(None, 'costume')
    loading = startup_observation(ui, 'loading')
    assert nav.step(obs).move.args.seconds == 1
    assert nav.step(obs).move.args.seconds == 2
    assert nav.step(loading).move.args.seconds == 1
    assert nav.unknown_waits == 0
    for seconds in (1, 2, 4, 8, 16):
        wait = nav.step(obs)
        assert wait.move.action == 'wait' and wait.move.args.seconds == seconds
        nav = RecoveryNavigator(None, 'costume').restore(nav.snapshot())
    stopped = nav.step(obs)
    assert stopped.move.action == 'stop' and "未识别" in stopped.reason
    assert not nav.journal
    old = nav.snapshot()
    del old['unknown_waits']
    old['loading_waits'] = 90
    nav = RecoveryNavigator(None, 'costume').restore(old)
    assert nav.unknown_waits == 0 and nav.loading_waits == 90
    assert nav.step(loading).move.action == 'stop'


def test_requested_navigation_restores_by_observing_before_any_retry():
    ui=BatchUI(); title = startup_observation(ui, 'title')
    original = RecoveryNavigator(None, 'costume')
    decision = original.step(title)
    original.before_dispatch(decision, title.frame.fingerprint)
    saved = original.snapshot()  # process exits before transport status is known
    nav = RecoveryNavigator(None, 'costume').restore(saved)
    assert nav.step(title).move.action == 'wait'
    assert nav.visits == {'startup_enter': 1}
    # Only after the same positively recognized safe control remains for the
    # entire wait budget is a second navigation proposed.
    for _ in range(89):
        assert nav.step(title).move.action == 'wait'
    retry = nav.step(title)
    assert retry.move.action == 'tap'
    dispatch(nav, title, retry)
    assert nav.visits == {'startup_enter': 2}
    for _ in range(90):
        assert nav.step(title).move.action == 'wait'
    assert nav.step(title).move.action == 'stop'
    assert len(nav.journal) == 2
    assert nav.journal[0]['dispatch_status'] == 'requested'
    assert nav.journal[0]['receipt']['status'] == 'no_effect'


def test_unknown_navigation_can_be_reconciled_without_repeating_input():
    ui=BatchUI(); title=startup_observation(ui, 'title')
    nav=RecoveryNavigator(None, 'equipment')
    decision=nav.step(title)
    nav.before_dispatch(decision, title.frame.fingerprint)
    nav.input_unknown(decision, title.frame.fingerprint)
    restored=RecoveryNavigator(None, 'equipment').restore(nav.snapshot())
    ui.phase='result'
    assert restored.step(current(ui)) is None
    assert restored.pending is None
    assert restored.journal[0]['dispatch_status'] == 'unknown'
    assert restored.journal[0]['receipt']['status'] == 'observed'
    assert restored.journal[0]['attempt'] == 1


def test_navigation_target_must_be_revalidated_before_writeahead():
    ui=BatchUI(); title=startup_observation(ui, 'title')
    nav=RecoveryNavigator(None, 'costume')
    decision=nav.step(title)
    world=startup_observation(ui, 'world')
    with pytest.raises(WorkflowViolation):
        nav.validate_candidate(world, decision)
    with pytest.raises(WorkflowViolation):
        nav.before_dispatch(decision, world.frame.fingerprint)
    assert not nav.journal


def test_recovery_rejects_replacement_panel_with_same_close_bounds():
    before = startup_observation(BatchUI(), 'move')
    nav = RecoveryNavigator(None, 'costume')
    decision = nav.step(before)
    after = before.model_copy(deep=True)
    panel = after.element('startup_panel')
    signature = bytes.fromhex(panel.attributes['panel_signature'])
    panel.attributes['panel_signature'] = bytes(255 - value for value in signature).hex()
    with pytest.raises(WorkflowViolation):
        nav.validate_candidate(after, decision)
    assert not nav.journal


@pytest.mark.parametrize('mutation', ['category', 'node', 'generic_close', 'attempts', 'missing_pending', 'transport', 'unknown_waits'])
def test_invalid_navigation_snapshot_does_not_clear_resource_recovery(mutation):
    ui=BatchUI(); title=startup_observation(ui, 'title')
    nav=RecoveryNavigator(None, 'costume')
    decision=nav.step(title); nav.before_dispatch(decision, title.frame.fingerprint)
    saved=deepcopy(nav.snapshot())
    if mutation == 'category': saved['category']='equipment'
    elif mutation == 'node': saved['pending']['node']='commit_batch'
    elif mutation == 'generic_close':
        saved['visits'] = {'startup_close_overlay': 1}
        saved['journal'][0]['node'] = saved['pending']['node'] = 'startup_close_overlay'
    elif mutation == 'attempts': saved['visits']['startup_enter']=3
    elif mutation == 'missing_pending': saved['pending']=None
    elif mutation == 'transport': saved['pending']['dispatch_status']='observed'
    elif mutation == 'unknown_waits': saved['unknown_waits']=6
    with pytest.raises(WorkflowViolation):
        RecoveryNavigator(None, 'costume').restore(saved)
    assert nav.snapshot()['pending']['dispatch_status'] == 'requested'


def test_unknown_category_switch_restores_to_original_category_without_retap():
    ui = BatchUI(); ui.category = 0
    nav = RecoveryNavigator(None, 'equipment')
    before = current(ui)
    decision = nav.step(before)
    assert nav.node.id == 'recovery_switch_category'
    nav.before_dispatch(decision, before.frame.fingerprint)
    nav.input_unknown(decision, before.frame.fingerprint)
    resumed = RecoveryNavigator(None, 'equipment').restore(nav.snapshot())
    for _ in range(resumed.pending.node.max_waits - 1):
        assert resumed.step(before).move.action == 'wait'
    unknown = ScreenObservation(frame=before.frame, observer_id=before.observer_id)
    for seconds in (1, 2, 4, 8, 16):
        wait = resumed.step(unknown)
        assert wait.move.action == 'wait' and wait.move.args.seconds == seconds
        assert resumed.last_effect.status == 'no_effect'
        assert resumed.pending.waits == resumed.pending.node.max_waits
        assert resumed.journal == nav.journal
        resumed = RecoveryNavigator(None, 'equipment').restore(resumed.snapshot())
    ui.category = 1  # switch reached the device, but its transport reply was lost
    assert resumed.step(current(ui)) is None
    assert resumed.pending is None
    assert resumed.visits == {'recovery_switch_category': 1}
    assert resumed.journal[0]['dispatch_status'] == 'unknown'
    assert resumed.journal[0]['receipt']['status'] == 'observed'
    assert not ui.inputs
