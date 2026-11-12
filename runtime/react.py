"""Goal loop: one observation, one decision, one input, then observe again.

Independent model review is reserved for resource operations/receipts, completion,
and application-declared ambiguous resource contexts. Pixels never gate navigation.
"""
from collections import deque
import time

from mobile.actions import execute
from mobile.adb import DeviceError
from mobile.screenshot import ScreenshotError
from perception.observation import ObservationError
from runtime.policy import LowConfidence, InvalidGeometry, SafetyViolation
from runtime.recovery import RecoveryRequired
from runtime.session import SessionViolation, StateResyncRequired
from runtime.sources import GoalSource, WorkflowSource
from runtime.targeting import TargetingError
from runtime.preconditions import check_navigation, reviewed_text_continuity
from perception.types import Box
from tasks.graph import WorkflowHandoff
from tasks.workflow import WorkflowViolation


def _review_reason(source, decision, observation, text):
    pending = source.session.pending
    if pending and pending['claim']['requires_receipt']:
        return 'resource_receipt'
    if decision.move.action == 'finish':
        return 'completion_evidence'
    claim = source.session.rules.claim(decision)
    if claim.requires_receipt or claim.capability or any(r.amount not in {0, None} for r in claim.resources):
        return 'resource_preconditions'
    application_gate = getattr(source.session.rules, 'review_reason', None)
    return application_gate(decision, observation, text) if application_gate else None


def run_goal(engine, *, goal, package, task_id, extra_forbidden, dry_run, launch, skill, observer, workflow=None):
    from runtime.engine import LoopStop
    adapter = engine.policy.adapter
    session = adapter.session
    local_verification = bool(workflow and workflow.local_verification)
    source = (GoalSource(adapter, workflow.observer if workflow else observer,
                         recovery_maximum=engine.limits.max_no_effect_attempts) if session else
              WorkflowSource(adapter, workflow))
    planning_mode = ('hybrid' if session and not local_verification else 'workflow') if workflow else 'react'
    limits, log, device = engine.limits, engine.log, engine.device
    started = time.monotonic()
    engine.deadline = started + limits.max_seconds
    step = executed = replans = streak = recovery_without_progress = 0
    recovery_limit = limits.max_replans + 1
    history = deque(maxlen=6)
    feedback = None
    last_screenshot = None
    status, reason = 'stopped', 'Maximum steps reached'
    should_reobserve = getattr(workflow, 'should_reobserve', None)
    rechecks_used = 0

    def capture(suffix=''):
        nonlocal last_screenshot
        engine.remaining()
        device.assert_foreground(package)
        screen = device.screenshot()
        last_screenshot = log.screenshot(step, screen.png, suffix)
        observation = engine._observe(screen, source)
        text = None
        if engine.text_backend:
            text = engine.text_backend.recognize(screen, min(10, engine.remaining()))
            text.validate_for(screen)
            log.event('ocr_evidence', step=step, phase='observe',
                      frame_fingerprint=screen.fingerprint, diagnostics=text.diagnostics)
        engine.remaining()
        return screen, observation, text

    def capture_with_rechecks(suffix='', *, reference=None):
        nonlocal rechecks_used
        screen, observation, text = capture(suffix)
        if not callable(should_reobserve):
            return screen, observation, text
        reference = reference if reference is not None else observation
        while rechecks_used < 2 and should_reobserve(reference, observation):
            rechecks_used += 1
            log.event('workflow_observation_recheck', step=step, phase=suffix or 'observe',
                      attempt=rechecks_used, frame_fingerprint=screen.fingerprint)
            device.wait(min(.25, engine.remaining()))
            screen, observation, text = capture(f'{suffix}_retry_{rechecks_used}')
        return screen, observation, text

    def reject(message, category='candidate'):
        nonlocal replans, streak, feedback
        replans += 1
        streak += 1
        feedback = dict(reason=message, instruction='The candidate was not executed. Observe again, correct the target or wait/stop. Do not replay previous input or merely increase confidence.')
        log.event('candidate_rejected', step=step, feedback=feedback)
        log.event('replan', step=step, category=category, reason=message, count=replans, streak=streak)
        history.append(dict(step=step, not_executed=True, reason=message))
        if streak > limits.max_replans:
            raise LoopStop('Candidate replan limit reached: ' + message)

    def wait_for_workflow_receipt(observation):
        effect = workflow.wait_for_receipt(observation)
        log.event('workflow_receipt_wait', step=step, action_id=session.pending['id'],
                  effect=effect.model_dump(), waits=workflow.pending.waits)
        device.wait(min(1, engine.remaining()))

    def settle_navigation(assessment, screen, basis, *, deferred=False):
        nonlocal streak, recovery_without_progress
        if not deferred:
            session.commit_observation(assessment, screen.fingerprint, basis=basis)
            source.recovery.settle(session.journal, screen.width, screen.height)
            if assessment.outcome == 'observed':
                recovery_without_progress = 0
        if assessment.outcome in {'observed', 'unexpected'}:
            streak = 0
        if assessment.outcome != 'none':
            log.event('effect_observed', step=step, assessment=assessment.model_dump(),
                      basis=basis, frame_fingerprint=screen.fingerprint)

    def validate_proposal(decision, screen, stage, *, fixed):
        engine.policy.validate(decision, screen, stage=stage)
        if session:
            session.ensure_next_action(decision, stage=stage)
            if not fixed:
                source.recovery.check(decision, screen.width, screen.height)

    log.event('task_start', task_id=task_id, goal=goal, package=package,
              skill=skill.metadata(), dry_run=dry_run, limits=limits.model_dump(),
              planning_mode=planning_mode, **engine.policy.context(), extra_forbidden=extra_forbidden,
              blocked_regions=engine.policy.blocked_regions)
    if session:
        log.event('autonomous_contract', **session.context())
    try:
        device.set_deadline(engine.deadline)
        if launch and not dry_run:
            log.event('launch_requested', package=package)
            device.launch_app(package)
            device.wait(min(3, engine.remaining()))
        for step in range(1, limits.max_steps + 1):
            rechecks_used = 0
            screen, observation, text = capture() if session and session.transaction else capture_with_rechecks()
            context = dict(goal=goal, package=package, task_id=task_id, history=list(history),
                extra_forbidden=extra_forbidden, **engine.policy.context(), step=step,
                steps_remaining=limits.max_steps-step, _task_skill=skill,
                observation=observation.model_dump(), **source.context())
            if text:
                context['local_text'] = text.model_dump()
            if feedback:
                context['candidate_feedback'] = feedback
                context['state_sync'] = feedback
            fixed = recovering = receipt_turn = False
            stage = None
            try:
                if workflow:
                    receipt_turn = bool(session and session.pending and
                        session.pending.get('origin') == 'workflow' and session.pending['claim']['requires_receipt'])
                    try:
                        candidate = (workflow.await_receipt(observation) if receipt_turn else
                                     workflow.propose_local(observation))
                        fixed = True
                        context['workflow'] = workflow.context()
                        log.event('workflow_observation', step=step, **context['workflow'])
                        if receipt_turn and workflow.last_effect.status != 'transition_verified':
                            wait_for_workflow_receipt(observation)
                            continue
                        if receipt_turn and local_verification:
                            reviewed, current, _ = capture('_review')
                            workflow.await_receipt(current)
                            if workflow.last_effect.status != 'transition_verified':
                                wait_for_workflow_receipt(current)
                                continue
                            effect = source.fixed_effect(workflow, current)
                            session.commit_workflow_receipt(effect, reviewed.fingerprint)
                            log.event('effect_observed', step=step, assessment=effect.model_dump(),
                                      basis='local_workflow_receipt', frame_fingerprint=reviewed.fingerprint)
                            log.event('autonomous_progress', step=step, **session.context())
                            continue
                        stage = workflow.dispatch_stage(candidate, workflow.observation)
                        decision = source.fixed_decision(candidate, workflow, workflow.observation) if session else candidate
                        if decision.move.action != 'wait':
                            recovery_without_progress = 0
                    except WorkflowHandoff as exc:
                        if not session or session.transaction:
                            raise LoopStop(str(exc)) from exc
                        if (not dry_run and session.pending and session.pending.get('origin') == 'workflow' and
                                workflow.last_effect is not None):
                            settle_navigation(source.fixed_effect(workflow, workflow.observation),
                                              screen, 'workflow_observation')
                            context.update(source.context())
                        if local_verification:
                            raise LoopStop(str(exc)) from exc
                        recovering = exc.navigation_only
                        if recovering:
                            if recovery_without_progress >= recovery_limit:
                                pending = session.pending
                                # Let the last allowed input receive one fresh observation.
                                # Its next candidate can run only if that receipt shows progress.
                                if (recovery_without_progress > recovery_limit or not pending or
                                        pending['dispatch_status'] != 'runtime_returned' or
                                        pending['claim']['requires_receipt']):
                                    raise LoopStop('Workflow model recovery budget exhausted without progress') from exc
                            recovery_without_progress += 1
                        context['workflow'] = workflow.context()
                        context['workflow_recovery'] = dict(reason=str(exc), navigation_only=recovering,
                            instruction=('Only navigate to a known workflow scene. Do not perform the task or finish it. '
                                         'Describe the immediate visible effect of each input. Starting a load or '
                                         'dismissing the current overlay can be an expected intermediate effect. '
                                         'Report observed only if the current screen confirms the prior input effect.'
                                         if recovering else 'Continue the original task using the same authorization ledger.'))
                        log.event('workflow_handoff', step=step, reason=str(exc), navigation_only=recovering,
                                  consecutive_rounds_without_progress=recovery_without_progress)
                        decision = source.propose(engine, screen, observation, context, step)
                else:
                    decision = source.propose(engine, screen, observation, context, step)
            except (StateResyncRequired, TargetingError) as exc:
                log.event('state_resync', step=step, feedback=dict(reason=str(exc)),
                          effect_contract=source.context()['effect_contract'])
                reject(str(exc), 'state')
                continue
            log.event('decision', step=step, decision=decision.model_dump(), screenshot=last_screenshot,
                      proposal_source='workflow' if fixed else 'model')

            # Settle navigation from this next observation before considering
            # the new candidate, even if that candidate is invalid or stop.
            if session and not (session.pending and session.pending['claim']['requires_receipt']):
                if not dry_run:
                    assessment = decision.previous_effect
                    basis = 'workflow_observation' if fixed else 'planner_next_observation'
                    deferred = (fixed and workflow.pending and decision.move.action == 'wait' and
                                assessment.outcome == 'no_effect')
                    settle_navigation(assessment, screen, basis, deferred=deferred)
            if recovering and recovery_without_progress > recovery_limit:
                raise LoopStop('Workflow model recovery budget exhausted without progress')
            if workflow and not fixed:
                claim = session.rules.claim(decision)
                if ((recovering and decision.move.action == 'finish') or claim.requires_receipt or claim.capability or
                        any(item.amount != 0 for item in claim.resources)):
                    reject('Workflow model actions cannot consume resources or finish during recovery',
                           'workflow_recovery')
                    continue
            if fixed and not receipt_turn and decision.move.action != 'stop':
                try:
                    validate_proposal(decision, screen, stage, fixed=True)
                except (LowConfidence, InvalidGeometry, StateResyncRequired) as exc:
                    reject(str(exc))
                    continue
            review_reason = _review_reason(source, decision, observation, text) if session and not local_verification else None
            if fixed and not local_verification and workflow.requires_review(decision):
                review_reason = review_reason or 'workflow_preconditions'
            if fixed and extra_forbidden and decision.move.action not in {'wait', 'stop'}:
                review_reason = review_reason or 'additional_user_restrictions'
            guard = None
            evidence = screen
            # Review unsettled resource receipts before rejecting the NEXT
            # candidate; the input ledger must not depend on the next plan.
            if review_reason:
                if stage and stage.phase == 'prepare':
                    reviewed, review_observation, review_text = capture_with_rechecks('_review', reference=observation)
                else:
                    reviewed, review_observation, review_text = capture('_review')
                if (reviewed.width, reviewed.height) != (screen.width, screen.height):
                    reject('Screen size or orientation changed; observe the new layout')
                    continue
                current_context, candidate = source.prepare_final_review(context, decision)
                current_context.update(observation=review_observation.model_dump(),
                    _reference_screen=screen, verification_phase=review_reason,
                    _targeting_required=False)
                if stage:
                    current_context['workflow_resource'] = dict(phase=stage.phase, key=stage.key,
                                                                expected_effect=decision.expected_effect)
                elif receipt_turn:
                    current_context['workflow_resource'] = {
                        **session.pending.get('resource_stage', {}),
                        'expected_effect': session.pending['expected_effect'],
                        'reviewing_receipt': True,
                    }
                log.event('review_required', step=step, reason=review_reason)
                try:
                    if fixed and not receipt_turn:
                        workflow.validate_candidate(review_observation, decision)
                    if receipt_turn:
                        verified = workflow.effect(review_observation)
                        if not verified or verified.status != 'transition_verified':
                            wait_for_workflow_receipt(review_observation)
                            continue
                    guard = source.review(engine, reviewed, candidate, current_context, step)
                    log.event('guard', step=step, verdict=guard.model_dump(),
                              screenshot=last_screenshot, reason=review_reason)
                    if session and session.pending and session.pending['claim']['requires_receipt']:
                        progressed = source.accept_effect(candidate, guard, reviewed, dry_run=dry_run)
                        if progressed:
                            streak = 0
                    if receipt_turn:
                        if not dry_run and session.pending is None:
                            log.event('effect_observed', step=step, assessment=guard.previous_effect.model_dump(),
                                      basis='independent_review', frame_fingerprint=reviewed.fingerprint)
                            log.event('autonomous_progress', step=step, **session.context())
                            continue
                        if not dry_run:
                            # Observe again with the same action ID and bounded waits.
                            device.wait(min(1, engine.remaining()))
                            continue
                    if not guard.same_page or not guard.target_unchanged:
                        reject('The reviewed action preconditions changed')
                        continue
                    engine.policy.validate_guard(guard, stage=stage)
                    if session:
                        session.compare_candidate(candidate, guard)
                    if session and not dry_run:
                        session.rules.record_scope(session, guard, reviewed.fingerprint)
                except StateResyncRequired as exc:
                    reject(str(exc), 'state')
                    continue
                except WorkflowViolation as exc:
                    reject(str(exc), 'workflow_preconditions')
                    continue
                evidence, observation, text = reviewed, review_observation, review_text
            if session:
                log.event('autonomous_progress', step=step, **session.context())

            if decision.move.action == 'stop':
                raise LoopStop(('Workflow stopped: ' if fixed else 'Model stopped: ') + decision.reason)
            if not fixed:
                try:
                    validate_proposal(decision, screen, stage, fixed=False)
                except (LowConfidence, InvalidGeometry, RecoveryRequired, StateResyncRequired) as exc:
                    reject(str(exc))
                    continue
            if time.monotonic()-evidence.captured_at > limits.max_observation_age_seconds:
                reject('Observation expired before dispatch')
                continue
            if decision.move.action == 'finish' and session and not local_verification:
                if guard is None or not guard.completion_verified:
                    raise SafetyViolation('Completion evidence was not verified')
                if not fixed:
                    if not dry_run:
                        source.complete(guard, observation)
                    status, reason = ('dry_run', 'Completion proposal checked; no input executed') if dry_run else (
                        'completed', decision.completion_evidence)
                    break
            if dry_run and not fixed:
                status, reason = 'dry_run', 'One proposed action checked; no input executed'
                break

            # A cheap final capture checks geometry and foreground, never full
            # screen equality. Resource targets additionally retain a local
            # stale-target gate, with no final remote model call.
            if stage and stage.phase == 'prepare':
                latest, latest_observation, latest_text = capture_with_rechecks('_verified', reference=observation)
            else:
                latest, latest_observation, latest_text = capture('_verified')
            if (latest.width, latest.height) != (screen.width, screen.height):
                reject('Screen size or orientation changed before input')
                continue
            if fixed:
                try:
                    workflow.validate_candidate(latest_observation, decision)
                    if local_verification:
                        engine.policy.validate(decision, latest, stage=stage)
                    if stage:
                        projected = workflow.current_observation(latest_observation)
                        if workflow.dispatch_stage(decision, projected) != stage:
                            raise WorkflowViolation('Resource opportunity changed before input')
                        current = source.fixed_decision(decision, workflow, projected)
                        if not local_verification:
                            session.compare_candidate(current, guard)
                        engine.policy.validate(current, latest, stage=stage)
                except WorkflowViolation as exc:
                    reject(str(exc), 'workflow_preconditions')
                    continue
            elif guard is None:
                try:
                    check_navigation(decision, observation, latest_observation, text, latest_text)
                except TargetingError as exc:
                    reject(str(exc))
                    continue
                newly_sensitive = _review_reason(source, decision, latest_observation, latest_text)
                if newly_sensitive:
                    reject('Latest observation requires resource verification: ' + newly_sensitive)
                    continue
            resource_metrics = {}
            if stage:
                resource_metrics = dict(verification='workflow_resource_semantics', background_exception=False)
            elif guard is not None and decision.move.action not in {'wait', 'back', 'finish'} and (session or not fixed):
                # Current price/quantity and target, not animated full background.
                delta = evidence.target_difference(latest, decision.target_bounds, include_context=False) if decision.target_bounds else evidence.difference(latest)
                if delta > limits.pre_action_change_threshold:
                    crop_reader = getattr(engine.text_backend, 'recognize_region', None)
                    try:
                        if not callable(crop_reader) or not decision.target_bounds:
                            raise TargetingError('Reviewed resource target changed before input')
                        b=decision.target_bounds
                        region=Box(left=b.left,top=b.top,right=b.right+1,bottom=b.bottom+1)
                        before=crop_reader(evidence,region,min(10,engine.remaining()))
                        after=crop_reader(latest,region,min(10,engine.remaining()))
                        before.validate_for(evidence);after.validate_for(latest)
                        check_navigation(decision,observation,latest_observation)
                        continuity=reviewed_text_continuity(before,after,session.rules.claim(guard).evidence)
                        if not continuity['anchor_verified'] and not guard.background_only_change:
                            raise TargetingError('Neither anchored text nor the resource review establishes background-only change')
                        resource_metrics=dict(text_continuity=continuity,target_difference=delta,
                            verification='reviewed_semantics_with_text_continuity',background_exception=True)
                    except TargetingError as exc:
                        reject(str(exc))
                        continue
            if time.monotonic()-evidence.captured_at > limits.max_observation_age_seconds:
                reject('Observation expired before input')
                continue
            log.event('screen_recheck', step=step, screenshot=last_screenshot,
                      **(resource_metrics or dict(verification='resource_target_continuity' if guard else 'geometry_and_foreground',
                                                 background_exception=False)))
            if dry_run:
                status, reason = 'dry_run', 'One proposed action checked; no input executed'
                break
            if decision.move.action == 'finish':
                if guard is not None and not guard.completion_verified:
                    raise SafetyViolation('Completion evidence was not verified')
                if session and local_verification:
                    workflow.complete(latest_observation)
                    session.complete_workflow(source.fixed_subgoal(workflow), decision.completion_evidence,
                                              latest.fingerprint)
                else:
                    if session:
                        source.complete(guard, latest_observation, workflow=workflow)
                    workflow.complete(latest_observation)
                status, reason = 'completed', decision.completion_evidence
                break
            if decision.move.action == 'wait':
                seconds = decision.move.args.seconds
                if seconds > engine.remaining():
                    raise LoopStop('Wait would exceed task deadline')
                log.event('observation_wait', step=step, seconds=seconds)
                device.wait(seconds)
                feedback = None
                continue
            if local_verification:
                reserve = getattr(workflow, 'reserve_input', None)
                if reserve is not None:
                    reserve(log, latest_observation)
            if session:
                source.before_dispatch(decision, latest.fingerprint, stage=stage, workflow=workflow if fixed else None)
            else:
                source.before_dispatch(decision, latest.fingerprint)
            log.event('action_requested', step=step, action=decision.move.model_dump(),
                      autonomous_action=source.action_record(),
                      workflow_node=workflow.node.id if fixed and workflow.node else None,
                      frame_fingerprint=latest.fingerprint)
            try:
                execute(device, decision.move)
            except (Exception, KeyboardInterrupt) as exc:
                source.input_unknown()
                if fixed:
                    workflow.input_unknown(decision, latest.fingerprint)
                log.event('action_result', step=step, success=False, outcome='unknown', error_type=type(exc).__name__)
                raise
            executed += 1
            source.dispatched(decision)
            if session and fixed:
                workflow.action_executed(decision)
            log.event('action_result', step=step, success=True, outcome='runtime_returned', action=decision.move.model_dump())
            history.append(dict(step=step, observation=decision.observation, move=decision.move.model_dump(),
                                target=decision.target, reason=decision.reason,
                                expected_effect=getattr(decision, 'expected_effect', '')))
            feedback = None
            device.wait(min(limits.settle_seconds, engine.remaining()))
    except KeyboardInterrupt:
        status, reason = 'interrupted', 'Execution interrupted'
    except (LoopStop, SafetyViolation, DeviceError, ScreenshotError, ObservationError,
            SessionViolation, WorkflowViolation) as exc:
        status, reason = 'stopped', str(exc)
    except Exception as exc:
        status, reason = 'error', 'Unexpected failure: ' + type(exc).__name__
    result = dict(task_id=task_id, status=status, reason=reason, steps=step,
        skill=skill.metadata(), executed_actions=executed, api_calls=engine.api_calls, replans=replans,
        elapsed_seconds=round(time.monotonic()-started, 3), last_screenshot=last_screenshot,
        log_dir=str(log.path.resolve()),
        completion_verification=('completion_evidence_review' if session else
                                 'workflow_terminal_observation') if status == 'completed' else None,
        planning_mode=planning_mode, **source.result())
    if workflow:
        result['workflow'] = workflow.result()
    log.event('task_end', **result)
    log.result(result)
    return result
