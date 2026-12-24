from __future__ import annotations

import json
import time
from collections import Counter, deque
from collections.abc import Callable

from pydantic import ValidationError

from models.base import ModelError, Reply, VisionModel
from runtime.runlog import RunLog
from core.schemas import Decision
from mobile.actions import execute
from mobile.adb import DeviceError
from mobile.device import Runtime
from perception.screenshot import ScreenshotError
from mobile.coordinates import convert_coordinates
from runtime.policy import SafetyPolicy, SafetyViolation, LowConfidence
from perception.freshness import FreshnessViolation
from core.settings import Limits
from tasks.skills import TaskSkill
from runtime.session import SessionViolation, StateResyncRequired
from runtime.sources import action_source
from runtime.verification import ActionVerifier
from tasks.workflow import Workflow, WorkflowViolation
from perception.changes import ChangeAnalyzer
from perception.observation import ObservationError, ScreenObservation
from perception.types import Box
from core.targeting import TargetLocation, location_to_pixels
from core.planning import coordinate_bound_schema
from runtime.targeting import TargetingError
from runtime.recovery import RecoveryRequired
from runtime.launch import LaunchForeground


class LoopStop(RuntimeError):
    pass


class Agent:
    def __init__(self, device: Runtime, model: VisionModel, guard_model: VisionModel,
                 limits: Limits, policy: SafetyPolicy, log: RunLog, *, text_backend=None):
        self.device, self.model, self.guard_model = device, model, guard_model
        self.limits, self.policy, self.log = limits, policy, log
        self.deadline = 0.0
        self.api_calls = 0
        self.consecutive_failures = 0
        self.change_analyzer = ChangeAnalyzer()
        self.text_backend = text_backend

    def _observe(self, screen, source) -> ScreenObservation:
        try:
            observer = source.observer
            bounded = getattr(observer, "observe_with_timeout", None)
            observation = bounded(screen, self.remaining()) if callable(bounded) else observer.observe(screen)
        except ObservationError:
            raise
        except ValueError as exc:
            raise ObservationError("Observation provider returned invalid evidence") from exc
        if not isinstance(observation, ScreenObservation):
            raise ObservationError("Observer returned an invalid observation type")
        observation.validate_for(screen)
        self.remaining()
        return observation

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise LoopStop("Task time limit reached")
        return remaining

    def launch(self, package):
        self.remaining()
        self.log.event('launch_requested', package=package)
        self.device.launch_app(package)
        foreground = LaunchForeground(self.device, self.log, package, self.deadline)
        foreground.observe(step=0)
        return foreground

    def _call(self, phase: str, step: int, call: Callable[[float], Reply], schema, screen=None, *, response_schema=None):
        for attempt in range(1, self.limits.api_attempts + 1):
            self.remaining()
            self.log.event("api_start", step=step, phase=phase, attempt=attempt)
            self.api_calls += 1
            started = time.monotonic()
            try:
                reply = call(self.remaining())
                # Persist the provider's original text before attempting local schema validation.
                self.log.event("api_reply", step=step, phase=phase, attempt=attempt,
                               raw=reply.raw, latency_ms=reply.latency_ms, usage=reply.usage,
                               coordinate_space=reply.coordinate_space)
                self.remaining()
                wire_schema = coordinate_bound_schema(response_schema or schema, reply.coordinate_space)
                value = schema.model_validate_json(reply.raw)
                if wire_schema is not schema:
                    wire_schema.model_validate_json(reply.raw)
                if reply.coordinate_space == "normalized_1000":
                    try:
                        if hasattr(value,'move'):
                            value = convert_coordinates(value, screen, to_pixels=True)
                        elif isinstance(value,TargetLocation):
                            value = location_to_pixels(value,screen)
                        elif hasattr(value,'target_location'):
                            value = value.model_copy(update={'target_location':location_to_pixels(value.target_location,screen)})
                    except ValueError as exc:
                        if isinstance(value,TargetLocation) or hasattr(value,'target_location'):
                            raise TargetingError('Model target coordinates violated the declared coordinate contract') from exc
                        raise TargetingError('Action coordinates violated the declared coordinate contract') from exc
                self.consecutive_failures = 0
                return value
            except (ModelError, ValidationError) as exc:
                if (isinstance(exc, ValidationError) and response_schema is not None and response_schema is not schema and
                        any('previous_effect' in e['loc'] for e in exc.errors(include_input=False))):
                    self.log.event('api_error', step=step, phase=phase, attempt=attempt,
                                   reason='Current effect contract mismatch')
                    raise StateResyncRequired('Reply referenced an invalid or settled effect; use the current effect contract') from exc
                if isinstance(exc, ValidationError) and phase == 'planner' and any(
                        any(k in {'target_bounds','x','y','x1','y1','x2','y2'} for k in e['loc'])
                        for e in exc.errors(include_input=False)):
                    self.log.event('api_error',step=step,phase=phase,attempt=attempt,reason='Invalid action geometry contract')
                    raise TargetingError('Model returned invalid action geometry; observe again') from exc
                if isinstance(exc,ValidationError) and any('bounds' in e['loc'] for e in exc.errors(include_input=False)) and (
                    phase == 'locator' or hasattr(schema,'model_fields') and 'target_location' in schema.model_fields):
                    self.log.event('api_error',step=step,phase=phase,attempt=attempt,
                                   reason='Invalid target geometry contract')
                    raise TargetingError('Model returned invalid target geometry; discard it and observe again') from exc
                self.consecutive_failures += 1
                reason = str(exc) if isinstance(exc, ModelError) else "JSON schema validation failed"
                self.log.event("api_error", step=step, phase=phase, attempt=attempt,
                               reason=reason, latency_ms=round((time.monotonic() - started) * 1000))
                retryable = isinstance(exc, ValidationError) or exc.retryable
                if not retryable or attempt >= self.limits.api_attempts or (
                    self.consecutive_failures >= self.limits.max_consecutive_failures
                ):
                    raise LoopStop(reason) from exc
                delay = min(self.limits.retry_delay_seconds * attempt, self.remaining(), 30)
                self.device.wait(delay)
        raise LoopStop("API retry limit reached")

    def run(self, *, goal: str, package: str, task_id: str, extra_forbidden: list[str],
            dry_run: bool = False, launch: bool = False, skill: TaskSkill | None = None,
            workflow: Workflow | None = None, autonomous_request=None, observer=None) -> dict:
        adapter = self.policy.adapter
        from tasks.graph import GraphWorkflow
        fixed = isinstance(workflow, GraphWorkflow)
        if (adapter.session is None) != (autonomous_request is None):
            raise ValueError('Task contract and execution mode do not match')
        if workflow is not None and (skill is None or skill.workflow is None or
                                     skill.workflow.id != workflow.id or task_id != skill.identity.task_id or
                                     package != skill.identity.package or observer is not None):
            raise ValueError("Local workflow requires its matching bound task skill and observer")
        if fixed:
            workflow.validate_request(autonomous_request)
            if workflow.local_verification and extra_forbidden:
                raise ValueError('This local workflow cannot evaluate custom visual restrictions')
        if autonomous_request is not None:
            if (adapter.session is None or (workflow is not None and not fixed) or
                skill is None or skill.mode != 'autonomous' or
                skill.identity.package != package or skill.identity.task_id != task_id or
                goal != adapter.session.request.goal or adapter.session.request != autonomous_request.to_contract()):
                raise ValueError('Autonomous mode requires the matching bound skill, goal and host policy')
            limits = {c.capability: c.maximum for c in skill.capability_limits}
            if any(c.capability not in skill.allowed_capabilities or c.maximum > limits.get(c.capability, 0)
                   for c in adapter.session.request.capabilities):
                raise ValueError('Autonomous request exceeds the bound skill capability limits')
            if not (fixed and workflow.local_verification) and not callable(getattr(self.model, 'plan_task', None)):
                raise ValueError('Autonomous model must implement structured task planning')
        if fixed or autonomous_request is not None:
            from runtime.react import run_goal
            return run_goal(self, goal=goal, package=package, task_id=task_id,
                            extra_forbidden=extra_forbidden, dry_run=dry_run,
                            launch=launch, skill=skill, observer=observer, workflow=workflow)
        source = action_source(adapter, workflow, observer,
                               recovery_maximum=self.limits.max_no_effect_attempts)
        verifier = ActionVerifier(source.binding.semantic_recheck)
        started = time.monotonic()
        self.deadline = started + self.limits.max_seconds
        step = 0
        executed_count = 0
        replans = 0
        replan_streak = 0
        last_screenshot = None
        previous_screen = None
        original_size = None
        unchanged = 0
        signatures: deque[str] = deque(maxlen=4 * self.limits.max_repeated_actions)
        history: deque[dict] = deque(maxlen=6)
        shadow_counts: Counter[str] = Counter()
        shadow_reports, shadow_errors = 0, 0
        last_executed = None
        state_feedback = None
        candidate_feedback = None

        def record_changes(phase, old_screen, new_screen, old_observation, new_observation,
                           decision, target_key):
            nonlocal shadow_reports, shadow_errors
            bounds = decision.target_bounds
            target = Box(left=bounds.left, top=bounds.top, right=bounds.right + 1, bottom=bounds.bottom + 1) if bounds else None
            try:
                report = self.change_analyzer.analyze(old_screen, new_screen, old_observation, new_observation,
                                                     target_key=target_key, target_bounds=target)
                self.log.event("change_analysis", step=step, phase=phase, report=report.model_dump())
                shadow_reports += 1
                shadow_counts.update(e.kind for e in report.events)
            except Exception as exc:
                # Diagnostic failure is never an approval. Existing guard and
                # freshness gates continue independently of shadow analysis.
                shadow_errors += 1
                self.log.event("change_analysis_error", step=step, phase=phase, error_type=type(exc).__name__)
        def replan(why: str, *, category='screen') -> None:
            nonlocal replans, replan_streak
            replans += 1
            replan_streak += 1
            self.log.event("replan", step=step, category=category, reason=why, count=replans,streak=replan_streak)
            if replan_streak > self.limits.max_replans:
                prefix = {'state':'State synchronization replan limit reached: ',
                          'candidate':'Candidate replan limit reached: '}.get(category,'Screen changed; replan limit reached: ')
                raise LoopStop(prefix + why)
            history.append({"step": step, "not_executed": True, "reason": why})

        def resync(exc):
            nonlocal state_feedback
            state_feedback = dict(reason=str(exc),
                instruction='Observe this fresh frame and follow effect_contract. Do not replay any historical input.')
            self.log.event('state_resync', step=step, feedback=state_feedback,
                           effect_contract=source.context().get('effect_contract'))
            replan('State synchronization required: ' + str(exc), category='state')

        def reject_uncertain(decision):
            nonlocal candidate_feedback
            candidate_feedback = dict(reason='The candidate was below the required confidence and was not executed.',
                rejected_target=decision.target, rejected_move=decision.move.model_dump(),
                instruction='Observe again and choose a clearly identified target or wait/stop. Do not merely increase the score for the same uncertain target.')
            self.log.event('candidate_rejected', step=step, feedback=candidate_feedback)
            replan('Candidate target is not established', category='candidate')
        status, reason = "stopped", "Maximum steps reached"
        self.log.event("task_start", task_id=task_id, goal=goal, package=package,
                       skill=skill.metadata() if skill else None,
                       dry_run=dry_run, limits=self.limits.model_dump(),
                       planning_mode='coordinate_contract',
                       **self.policy.context(),
                       extra_forbidden=extra_forbidden,
                       blocked_regions=self.policy.blocked_regions)
        if adapter.session is not None:
            self.log.event("autonomous_contract", **adapter.session.context())
        try:
            self.device.set_deadline(self.deadline)
            if launch and not dry_run:
                self.launch(package)
            for step in range(1, self.limits.max_steps + 1):
                self.remaining()
                screen = self.device.screenshot()
                last_screenshot = self.log.screenshot(step, screen.png)
                self.remaining()
                self.device.assert_foreground(package)
                self.remaining()
                size = (screen.width, screen.height)
                if original_size is None:
                    original_size = size
                if size != original_size:
                    raise LoopStop("Screen size or orientation changed")
                observation = self._observe(screen, source)
                observed_after_execution = last_executed is not None
                if last_executed is not None:
                    old_screen, old_observation, old_decision, old_target = last_executed
                    record_changes("after_action", old_screen, screen, old_observation, observation,
                                   old_decision, old_target)
                    last_executed = None
                if previous_screen and previous_screen.difference(screen) <= self.limits.unchanged_threshold:
                    if observed_after_execution:
                        unchanged += 1
                else:
                    unchanged = 0
                previous_screen = screen
                context = {"goal": goal, "package": package, "task_id": task_id, "history": list(history),
                           "extra_forbidden": extra_forbidden,
                           **self.policy.context(),
                           "step": step, "steps_remaining": self.limits.max_steps - step}
                if skill:
                    context["_task_skill"] = skill
                context['observation'] = observation.model_dump()
                context.update(source.context())
                if state_feedback:
                    context['state_sync'] = state_feedback
                if candidate_feedback:
                    context['candidate_feedback'] = candidate_feedback
                try:
                    decision = source.propose(self, screen, observation, context, step)
                except StateResyncRequired as exc:
                    resync(exc)
                    continue
                except TargetingError as exc:
                    candidate_feedback = dict(reason=str(exc),instruction='Locate a unique current target from new evidence; do not guess coordinates.')
                    self.log.event('target_rejected',step=step,reason=str(exc))
                    replan(str(exc),category='target')
                    continue
                self.remaining()
                context.update(source.context())
                self.log.event("decision", step=step, decision=decision.model_dump(), screenshot=last_screenshot)
                stop_requested = decision.move.action == 'stop'
                if stop_requested and not source.has_pending_effect():
                    raise LoopStop(("Workflow" if workflow is not None else "Model") + " stopped: " + decision.reason)
                candidate_error = None
                try:
                    self.policy.validate(decision, screen)
                except SafetyViolation as exc:
                    if not source.has_pending_effect():
                        if isinstance(exc, LowConfidence) and adapter.session is not None:
                            reject_uncertain(decision)
                            continue
                        raise
                    candidate_error = exc

                # Review a NEW full screenshot, paired with the planner's reference.
                self.remaining()
                self.device.assert_foreground(package)
                review_screen = self.device.screenshot()
                last_screenshot = self.log.screenshot(step, review_screen.png, "_review")
                if (review_screen.width, review_screen.height) != original_size:
                    raise LoopStop("Screen size or orientation changed before guard")
                review_observation = self._observe(review_screen, source)
                record_changes("before_guard", screen, review_screen, observation, review_observation,
                               decision, source.target_key)
                bounds = decision.target_bounds
                # The guard sees context changes before any pixel-based rejection.
                guard_context = {**context, "observation": review_observation.model_dump(), "_reference_screen": screen}
                try:
                    guard = source.review(self,review_screen,decision,guard_context,step)
                    self.log.event("guard", step=step, verdict=guard.model_dump(), screenshot=last_screenshot)
                    progressed = source.accept_effect(decision, guard, review_screen, dry_run=dry_run)
                except StateResyncRequired as exc:
                    resync(exc)
                    continue
                except TargetingError as exc:
                    candidate_feedback = dict(reason=str(exc),instruction='The review geometry was invalid; obtain fresh evidence without replaying input.')
                    self.log.event('target_rejected',step=step,reason=str(exc))
                    replan(str(exc),category='target')
                    continue
                if (adapter.session is not None and decision.previous_effect != guard.previous_effect):
                    self.log.event('effect_assessment_updated', step=step, basis='latest_independent_observation',
                        proposed=decision.previous_effect.model_dump(), reviewed=guard.previous_effect.model_dump())
                if not dry_run and adapter.session is not None:
                    self.log.event('autonomous_progress', step=step, **adapter.session.context())
                if progressed:
                    unchanged = 0
                    replan_streak = 0
                if candidate_error is not None:
                    if isinstance(candidate_error, LowConfidence) and adapter.session is not None:
                        self.policy.validate_guard(guard)
                        reject_uncertain(decision)
                        continue
                    raise candidate_error
                if stop_requested:
                    raise LoopStop('Model stopped: ' + decision.reason)
                if not guard.same_page or (bounds is not None and not guard.target_unchanged):
                    replan("Guard found a page or target change")
                    continue
                self.policy.validate_guard(guard)
                try:
                    source.check_guard(decision, guard)
                except StateResyncRequired as exc:
                    resync(exc)
                    continue
                except (TargetingError,RecoveryRequired) as exc:
                    candidate_feedback = dict(reason=str(exc),instruction='The candidate was not executed. Use new localization evidence and a different safe target, wait or stop.')
                    self.log.event('candidate_rejected',step=step,feedback=candidate_feedback)
                    replan(str(exc),category='target')
                    continue
                if not dry_run and adapter.session is not None:
                    adapter.rules.record_scope(adapter.session, guard, review_screen.fingerprint)
                try:
                    source.validate_candidate(review_observation, decision)
                except WorkflowViolation as exc:
                    replan(str(exc))
                    continue
                self.remaining()
                age_reference = screen
                if time.monotonic() - age_reference.captured_at > self.limits.max_observation_age_seconds:
                    raise LoopStop("Observation too old after model calls")
                # A second capture rejects stale coordinates, popups, rotations and app switches.
                self.device.assert_foreground(package)
                self.remaining()
                verified = self.device.screenshot()
                last_screenshot = self.log.screenshot(step, verified.png, "_verified")
                if (verified.width, verified.height) != original_size:
                    raise LoopStop("Screen size or orientation changed before action")
                verified_observation = self._observe(verified, source)
                record_changes("before_input", review_screen, verified, review_observation, verified_observation,
                               decision, source.target_key)
                try:
                    source.validate_candidate(verified_observation, decision)
                    freshness, final_guard = verifier.verify(self, source, screen, review_screen, verified,
                        decision, guard, context, step, verified_observation)
                except (FreshnessViolation, WorkflowViolation, TargetingError, RecoveryRequired) as exc:
                    candidate_feedback = dict(reason=str(exc),instruction='The candidate was not executed; re-observe and resolve its invalid preconditions.')
                    replan(str(exc))
                    continue
                except StateResyncRequired as exc:
                    resync(exc)
                    continue
                self.log.event("screen_recheck", step=step, screenshot=last_screenshot, **freshness)
                if freshness["background_exception"]:
                    self.log.event("background_motion_accepted", step=step,
                                   basis=freshness.get("verification", "pixel_continuity"))
                self.remaining()
                if time.monotonic() - verified.captured_at > self.limits.max_observation_age_seconds:
                    raise LoopStop('Final action evidence too old before dispatch')
                if decision.move.action == "finish":
                    if not final_guard.completion_verified:
                        raise SafetyViolation("Completion not independently verified")
                    if not dry_run:
                        source.complete(final_guard, verified_observation)
                    status, reason = ("dry_run", "Completion proposal reviewed; no input executed") if dry_run else (
                        "completed", decision.completion_evidence)
                    break

                if unchanged >= self.limits.max_unchanged_screens:
                    raise LoopStop("Screen unchanged across too many steps")
                signature_data = source.signature(decision, screen)
                signature = json.dumps(signature_data, sort_keys=True)
                signatures.append(signature)
                recent = list(signatures)
                # Detect repeated single actions and alternating cycles of up to four actions.
                repeats = self.limits.max_repeated_actions
                for period in range(1, 5):
                    if len(recent) >= period * repeats and recent[-period * repeats:] == recent[-period:] * repeats:
                        raise LoopStop("Repeated action cycle detected")
                if dry_run:
                    status, reason = "dry_run", "One proposed action reviewed; no input executed"
                    break
                if decision.move.action == "wait" and decision.move.args.seconds > self.remaining():
                    raise LoopStop("Wait would exceed task deadline")
                self.remaining()
                source.before_dispatch(decision, verified.fingerprint)
                # Durable write before dispatch; a crash between these two records is an unknown outcome.
                self.log.event("action_requested", step=step, action=decision.move.model_dump(),
                               autonomous_action=source.action_record())
                try:
                    execute(self.device, decision.move)
                except Exception as exc:
                    source.input_unknown()
                    self.log.event("action_result", step=step, success=False, outcome="unknown",
                                   error_type=type(exc).__name__)
                    raise
                executed_count += 1
                source.dispatched(decision)
                state_feedback = None
                candidate_feedback = None
                last_executed = (screen, observation, decision, source.target_key)
                self.log.event("action_result", step=step, success=True, outcome="runtime_returned",
                               action=decision.move.model_dump())
                history.append({"step": step, "observation": decision.observation,
                                "move": decision.move.model_dump(), "reason": decision.reason})
                self.device.wait(min(self.limits.settle_seconds, self.remaining()))
        except KeyboardInterrupt:
            status, reason = "interrupted", "Execution interrupted"
        except (LoopStop, SafetyViolation, DeviceError, ScreenshotError, WorkflowViolation, ObservationError, SessionViolation) as exc:
            status, reason = "stopped", str(exc)
        except Exception as exc:
            # Avoid accidentally writing credentials or provider payloads from arbitrary exceptions.
            status, reason = "error", "Unexpected failure: " + type(exc).__name__
        result = {"task_id": task_id, "status": status, "reason": reason, "steps": step,
                  "skill": skill.metadata() if skill else None,
                  "executed_actions": executed_count, "api_calls": self.api_calls,
                  "replans": replans,
                  "elapsed_seconds": round(time.monotonic() - started, 3),
                  "last_screenshot": last_screenshot, "log_dir": str(self.log.path.resolve()),
                  "completion_verification": "vision_guard" if status == "completed" else None}
        result["change_analysis"] = {"mode": "shadow", "reports": shadow_reports,
                                     "errors": shadow_errors, "events": dict(shadow_counts)}
        result.update(source.result())
        self.log.event("task_end", **result)
        self.log.result(result)
        return result
