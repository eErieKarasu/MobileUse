"""One device decision at a time for an explicitly requested device conversation."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from time import monotonic

from pydantic import ValidationError

from mobile.adb import DeviceError
from mobile.coordinates import rescale_pixels
from models.base import ModelError, ModelTimeout
from perception.screenshot import ScreenshotError
from phone_agent.actions import (
    check_input_frames, dispatch_visual, return_home, review_text, wait_for_step,
)
from phone_agent.app_open import AppOpening, requested_app
from phone_agent.changes import watch_changes
from phone_agent.control import ChatControl, ChatHalted
from phone_agent.decisions import (
    PHONE_MODEL, SKILL_REVIEW_PROMPT, GoalCheck, SkillAuthorization, SkillMove, is_back_request, is_home_request,
)
from phone_agent.events import EventBus, TargetMarkedEvent
from phone_agent.grounding import review_action
from phone_agent.live import LiveSession
from phone_agent.home_state import NAVIGATION_TARGETS, RECENTS_RECEIPT, before_navigation, navigation_effect
from phone_agent.skill import SkillContext, SkillRejected
from phone_agent.skill_registry import phone_skills
from phone_agent.steps import TurnSteps
from phone_agent.ui_evidence import sensitive_action
from phone_agent.ui_actions import ControlRequest, bind_control, requested_control, try_control_request, wait_for_control_effect
from phone_agent.verification import verify_goal
from runtime.application import ApplicationAdapter, GenericRules
from runtime.policy import SafetyPolicy, SafetyViolation
from perception.freshness import FreshnessViolation


@dataclass
class PhoneChat:
    goal: str
    history: list[dict]
    control: ChatControl
    on_message: Callable[[str], None]
    on_target: Callable | None = None
    text_input: Callable[[str, str], bool] | None = None
    on_step: Callable[[dict], None] | None = None
    prepare_search_replacement: Callable[[str], Callable[[str], None] | None] | None = None
    read_search_text: Callable | None = None
    on_search_geometry: Callable[[dict], None] | None = None
    on_search_review_frame: Callable[..., dict] | None = None
    read_search_completions: Callable | None = None
    on_search_readback: Callable[[dict], bool | None] | None = None
    event_bus: EventBus | None = None
    on_search_result: Callable | None = None
    live: LiveSession | None = None


@dataclass(frozen=True)
class InputEffect:
    expected: str
    observe: Callable
    already_satisfied: bool = False


class Orchestrator:
    """Own the goal, budget, safety gate, fast-path router, and skill/action dispatch."""

    def __init__(self, device, model, guard, settings, chat):
        self.device, self.model, self.guard = device, model, guard
        self.chat, self.control = chat, chat.control
        self.limits = settings.limits
        self.deadline = monotonic() + self.limits.max_seconds
        self.events = chat.event_bus or EventBus()
        if chat.event_bus is None and chat.on_target is not None:
            self.events.subscribe(
                lambda ev: chat.on_target(ev.screen, ev.x, ev.y, ev.bounds, serial=ev.serial),
                TargetMarkedEvent,
            )
        self.steps = TurnSteps(
            chat.on_step,
            on_search_geometry=chat.on_search_geometry,
            on_search_review_frame=chat.on_search_review_frame,
            event_bus=chat.event_bus,
        )
        self.policy = SafetyPolicy(settings.safety.min_confidence, adapter=ApplicationAdapter(GenericRules(), PHONE_MODEL))
        self.context = dict(
            goal=chat.goal,
            conversation=chat.history,
            actions=[],
            stage="goal",
            extra_forbidden=settings.safety.extra_forbidden,
            _model_binding=PHONE_MODEL,
        )
        self.apps = AppOpening(self)
        self.serial = getattr(getattr(device, "adb", None), "serial", None)
        self.control_request = requested_control(chat.goal)
        self.previous = None
        self.single_back = is_back_request(chat.goal)
        self.wait_frame = None
        self.replans = 0
        self.last_rejection = None
        self.changes = None
        self.tools = {name: callable(getattr(device, name, None)) for name in ("tap", "swipe", "home", "back", "recents")}
        self.tools.update(
            launch_app=self.apps.has_launcher,
            screenshot=True,
            foreground_package=self.apps.can_observe,
            text=bool(chat.text_input or callable(getattr(device, "type_ascii", None))),
        )
        self.skills = phone_skills(self.skill_context(), self.apps, self.policy, self.tools)
        self.context["tools"] = self.tools
        self.coordinate_space = (settings.phone_model or settings.model).coordinate_space
        self.requires_review = bool(sensitive_action(chat.goal)
                                    or any(rule.strip() for rule in settings.safety.extra_forbidden))

    @property
    def planner(self):
        return self.skills.planner(self.coordinate_space)

    def remaining(self):
        self.control.check()
        seconds = self.deadline - monotonic()
        if seconds <= 0:
            raise ChatHalted("操作已达到本次时间上限。")
        return seconds

    def capture(self):
        self.remaining()
        return self.device.screenshot()

    def skill_context(self) -> SkillContext:
        return SkillContext(
            device=self.device,
            model=self.model,
            guard=self.guard,
            limits=self.limits,
            control=self.control,
            changes=self.changes,
            events=self.events,
            steps=self.steps,
            chat=self.chat,
            context=self.context,
            serial=self.serial,
            remaining=self.remaining,
            capture=self.capture,
            _verify_goal=self.check_goal,
        )

    def check_goal(self, check, before=None, *, dispatched=False, package=None, retry=True,
                   observed_effect=None, skill_call=None, on_ready=None):
        self.steps.update("verifying")
        try:
            if check.foreground_app and not package:
                package = self.apps.expected_package(check.foreground_app)
            result = verify_goal(
                self.device,
                self.guard,
                goal_check=check,
                context=self.context,
                limits=self.limits,
                remaining=self.remaining,
                wait=self.control.wait,
                before=before,
                expected_package=package,
                skill_call=skill_call,
                on_ready=on_ready,
                on_loading=lambda evidence: self.steps.update("verifying", observation=evidence),
            )
        except (DeviceError, ScreenshotError, ModelError, ValidationError) as exc:
            self.control.check()
            reason = "等待结果核验超时。" if isinstance(exc, ModelTimeout) else "没能取得有效的核验结果。"
            raise ChatHalted(("操作已发送。" if dispatched else "") + reason) from exc
        self.remaining()
        if result.state == "ready":
            if observed_effect:
                self.steps.observe_dispatch(observed_effect)
            self.steps.update("verified", evidence=result.evidence, **({"effect": "matched"} if dispatched else {}))
            return dict(status="completed", reason=self.steps.display_text(result.answer))
        if result.state == "replan" and retry and not skill_call:
            self.replans += 1
            if self.replans <= self.retry_limit(dispatched):
                self.steps.update("executed" if dispatched else "unverified", evidence=result.evidence)
                self.context["feedback"] = "完整目标尚未通过核验。" + result.evidence
                return None
        reason = ("" if retry else "操作已发送，暂时无法确认结果。") + self.steps.display_text(result.evidence)
        self.steps.update("unverified", evidence=reason)
        raise ChatHalted(reason)

    def retry_limit(self, input_allowed):
        return self.limits.max_replans if input_allowed else min(1, self.limits.max_replans)

    def replan(self, reason, *, target=None):
        is_input = self.steps.current["action"] != "finish"
        outcome = "这一步未执行。" if is_input else "本次未能核验结果。"
        self.steps.update("skipped", evidence=reason + outcome)
        self.replans += 1
        rejection = (reason, target) if target else None
        repeated = rejection and rejection == self.last_rejection
        self.last_rejection = rejection
        if repeated or self.replans > self.retry_limit(is_input):
            raise ChatHalted(reason + ("这一步未执行。" if is_input else "我还无法确认任务已完成。"))
        self.context["feedback"] = reason + outcome + "请根据新截图判断，仍有阻碍时用 ask 或 stop 说明进展和原因。"

    def clear_pending(self):
        self.previous = self.steps.dispatched = None
        self.context.pop("pending_observation", None)
        self.context.pop("feedback", None)
        self.replans = 0
        self.last_rejection = None

    def _authorize(self, decision, source, description):
        request = dict(goal=self.chat.goal, foreground_package=source,
                       extra_forbidden=self.context["extra_forbidden"], tool_evidence=self.context.get("tool_evidence", []),
                       skill_description=description, candidate=decision.model_dump(include={"move", "on_success"}))
        review = review_text(self, request, SKILL_REVIEW_PROMPT, SkillAuthorization)
        self.steps.current["review"] = review.reason
        if not review.allow or review.risks:
            raise SafetyViolation("Skill authorization rejected")

    def _run_skill(self, ctx, decision, source):
        try:
            skill, args = self.skills.bind(decision.move, source)
        except SkillRejected as exc:
            return self.replan(str(exc))
        # Authorize the request only. Each skill binds its own live input targets.
        self._authorize(decision, source, skill.description)
        self.steps.observe_dispatch(decision.observed_effect)
        self.clear_pending()
        actions = self.context["actions"]
        start = len(actions)
        result = skill.run(ctx, **args)
        self.remaining()
        reason = self.steps.display_text(result.reason)
        if result.status != "success":
            return dict(status="stopped", reason=reason)
        if decision.on_success == "finish" and not self.requires_review:
            return dict(status="completed", reason=reason)
        # Dispatch events retain individual receipts. Subsequent decisions need
        # the verified operation, not repeated coordinates and input payloads.
        number = self.steps.current["number"]
        if len(actions) > start:
            self.context["actions"] = actions[:start] + [dict(
                number=number, skill=skill.name, operations=[a["move"]["action"] for a in actions[start:]])]
        self.context.pop("feedback", None)
        self.context["stage"] = "goal"
        self.context.setdefault("tool_evidence", []).append(dict(
            number=number, skill=skill.name, evidence=reason, result=result.data))
        self.requires_review = True

    def start(self):
        goal = self.chat.goal
        if is_home_request(goal) and self.tools["home"]:
            self.context["stage"] = "home"
            return return_home(self)
        name = requested_app(goal)
        if name:
            # A compact command can also be the exact installed label of a single app.
            task = self.apps.resolve_requested(name)
            if task.package:
                self.context["stage"] = "launch_app"
                return self.apps.open(task)
            self.context["unresolved_app_names"] = [name]
        if self.control_request:
            return try_control_request(self, self.control_request)

    def run(self):
        with self.steps.track(self.control), self.control.own_device(self.device):
            self.device.set_deadline(self.deadline)
            with self.control.observe_live(self.chat.live, self.deadline):
                with watch_changes(self.device, self.control, self.remaining) as self.changes:
                    return self._run_steps()

    def _run_steps(self):
        result = self.start()
        if result:
            return result
        number = int(self.steps.current.get("status") == "verified")
        for iteration in range(number, self.limits.max_steps):
            row = self.steps.current
            if row.get("action") != "finish" or row.get("status") not in {"skipped", "unverified"}:
                number += 1
            if number > self.limits.max_steps:
                break
            self.steps.begin(number, title="判断下一步")
            self.remaining()
            source = self.foreground()
            self.context["foreground_package"] = source
            result = self.step(source, first=iteration == 0)
            if result:
                return result
            # A skill may have consumed multiple numbered steps.
            number = max(number, self.steps.current.get("number", number))
        raise ChatHalted("操作已达到本次步数上限。")

    def foreground(self):
        return self.device.foreground_package() if self.apps.can_observe else None

    def _decide(self, screen=None, before=None):
        binding = self.skills.planner(None) if screen is None else self.planner
        if binding is None:
            return None
        context = dict(self.context, _model_binding=binding, skills=self.skills.descriptions())
        if before:
            context["_before_action"] = before
        reply = self.model.decide(screen, context, self.remaining())
        self.remaining()
        if screen is not None and reply.coordinate_space not in {"original_pixel", "normalized_1000"}:
            raise ChatHalted("模型返回了无法识别的屏幕坐标。")
        return self.skills.read(reply, screen, binding=binding if screen is None else None)

    def _live_decide(self):
        context = {key: value for key, value in self.context.items() if not key.startswith("_")}
        context["skills"] = self.skills.descriptions()
        sample, reply = self.chat.live.decide(self.planner, context, self.coordinate_space, self.capture)
        self.remaining()
        if reply.coordinate_space != self.coordinate_space:
            raise ChatHalted("Live 模型返回的坐标系与任务配置不一致。")
        return sample, reply, self.skills.read(reply, sample)

    def step(self, source, *, first):
        # Requesting a screenshot consumes neither an action nor another step.
        if self.chat.live or not first or self.single_back or getattr(self.model, "supports_text_planning", False) is not True:
            return self.visual_step(source)
        decision = self._decide()
        if decision is None:
            # The foreground may have changed during the text request.
            source = self.foreground()
            self.context["foreground_package"] = source
            return self.visual_step(source)
        self.steps.candidate(decision)
        self.policy.validate(decision, None)
        move = decision.move
        if isinstance(move, SkillMove):
            return self._run_skill(self.skill_context(), decision, source or self.apps.current_package())
        if move.action == "launch_app":
            name = move.args.app_name
            if name not in self.chat.goal or move.args.verification != "foreground":
                return self.replan("无法直接绑定指定的应用启动目标。")
            task = self.apps.resolve_requested(name)
            if task.package:
                self._authorize(decision, source, "仅将指定应用启动到前台。")
            result = self.apps.open(task)
        elif move.action == "home":
            result = return_home(self)
        elif move.action == "recents":
            if self.requires_review:
                self._authorize(decision, source, "只显示最近任务界面，不选择或关闭应用。")
            effect = self.bind_effect(decision, source, None, None)
            if not effect.already_satisfied:
                self.skill_context().dispatch(self.device.recents, move=move.model_dump(), target="显示最近任务",
                                              purpose=move.action, expected=effect.expected, receipt=RECENTS_RECEIPT)
            effect.observe(self.changes)
            result = dict(status="completed", reason=effect.expected)
        else:
            raise SafetyViolation("Unsupported native action")
        if decision.on_success == "finish":
            return result
        self.clear_pending()

    def visual_step(self, source):
        ctx = self.skill_context()
        state = ctx.screen_state(source)
        window = state.foreground_window() if source else None
        waited, self.wait_frame = self.wait_frame, None
        relative = self.previous and self.steps.dispatched and (
            self.single_back or self.previous[0].action in {"back", "swipe"})
        before = self.previous[1] if relative else None
        native_back = (self.single_back and not self.context["actions"] and self.tools["back"] and window
                       and not self.requires_review and source != "com.android.systemui"
                       and getattr(state.ui_tree()[0], "sole_package", None) == source)
        live = self.chat.live if not native_back else None
        if live:
            reference, reply, decision = self._live_decide()
        else:
            reference = waited[2] if waited and waited[:2] == (source, window) else state.screenshot()
        if native_back:
            decision = PHONE_MODEL.decision_schema(
                move=dict(action="back", args={}), observation="Android 已确认前台应用和焦点窗口。",
                reason="返回上一层。", target="系统返回键", target_bounds=None, confidence=1.0, risks=[],
                expected_change="当前页面或浮层退出，显示上一层。", completion_evidence="")
        elif not live:
            decision = self._decide(reference, before)
        steps, move = self.steps, decision.move
        steps.candidate(decision)
        if move.action in {"ask", "stop"}:
            steps.update("interrupted", evidence=decision.reason)
            return dict(status="stopped", reason=steps.display_text(decision.reason))
        if self.single_back and self.context["actions"] and move.action not in {"finish", "wait"}:
            raise ChatHalted("已执行一次返回，还不能确认是否到达上一层。为避免多退一层，我没有再次返回。")
        self.policy.validate(decision, reference)
        if live and not isinstance(move, SkillMove) and move.action != "wait":
            # A delayed proposal could click a different item or claim a result on a page
            # that has already disappeared. Bind it to the current native screen first.
            if move.action == "swipe" and live.scroll_interrupted():
                return self.replan("实时画面已改变，先核对当前列表。")
            native = state.screenshot()
            if (monotonic() - reference.arrival > self.limits.max_observation_age_seconds
                    or not reference.matches_screen(native, decision.target_bounds)):
                live.refresh(native)
                return self.replan("决策期间画面发生变化或已过期，将重新核对当前页面。")
            if self.coordinate_space == "normalized_1000":
                decision = self.skills.read(reply, native)
            else:
                decision = rescale_pixels(decision, reference, native)
            move, reference = decision.move, native
            self.policy.validate(decision, reference)

        # Keep model observations on the corresponding receipt, separate from verified facts.
        if move.action != "finish" and steps.matches_dispatch(decision.observed_effect):
            self.context["actions"][-1]["observed_effect"] = decision.observed_effect.model_dump()

        if isinstance(move, SkillMove):
            return self._run_skill(ctx, decision, source or self.apps.current_package())
        if move.action in NAVIGATION_TARGETS and not self.tools[move.action]:
            raise ChatHalted("当前设备不支持请求的系统导航操作。")
        check = decision.goal_check
        if move.action == "finish":
            if self.single_back and not self.context["actions"]:
                return self.replan("还没有执行返回，无法判断页面是否已退回上一层。")
            return self.finish_observation(state, window, reference, before, decision)
        if move.action == "launch_app":
            task = self.apps.resolve(move.args.app_name)
            if not self.apps.can_launch(task):
                self.context["visual_app_hint"] = dict(name=task.name, direct_launch_available=False)
                return self.replan("系统启动工具无法唯一定位这个应用，请根据当前画面选择可见入口。")
            self.apps.open(task, decision)
            self.clear_pending()
            return None

        icon = None
        if move.action == "tap" and decision.opens_app and self.apps.can_observe:
            icon = self.apps.resolve(decision.opens_app)
        purpose = "launch_app" if icon else move.action
        if move.action == "wait":
            self.announce(decision)
            latest = wait_for_step(ctx, decision, reference)
            if latest:
                self.wait_frame = source, window, latest
            return None
        try:
            if native_back:
                reviewed, guard, target = reference, None, None
            else:
                reviewed, guard, target = review_action(
                    ctx, state, reference, decision, purpose, fresh_reference=bool(live))
            if guard:
                self.policy.validate_guard(guard)
            effect = self.bind_effect(decision, source, icon, check, target)
            latest = reference if native_back else self.capture()
            check_input_frames(reference, reviewed, latest, decision, guard, self.limits,
                               navigation=bool(source and move.action == "tap" and not any(self.context["extra_forbidden"])))
            if not effect.already_satisfied:
                self.announce(decision)
                dispatch_visual(ctx, state, decision, latest, previous=self.previous, expected=effect.expected,
                                purpose=purpose, foreground=self.foreground, window=window)
        except FreshnessViolation as exc:
            return self.replan(exc.user_reason, target=(source, move.action, decision.target))
        steps.observe_dispatch(decision.observed_effect)
        if effect.already_satisfied:
            self.clear_pending()
            effect.observe(None)
        else:
            # A launcher icon has its own package and visual check in observe_icon.
            unknown_tap = move.action == "tap" and not icon and (
                decision.tap_purpose != "navigation" or (guard and not guard.navigation_only))
            # Without a bound editor or an expected effect a text receipt could
            # otherwise be mistaken for completion of the subsequent operation.
            unbound_text = move.action == "text" and not target and not decision.expected_change
            if unknown_tap or unbound_text or sensitive_action(decision.target) or guard and guard.resource != "none":
                self.requires_review = True
            self.context.pop("pending_observation", None)
            self.context.pop("feedback", None)
            self.previous = move, latest
            result = effect.observe(self.changes)
            if result:
                return result
        if check and self.requires_review and not self.single_back:
            return self.check_goal(check, latest, dispatched=not effect.already_satisfied)
        self.replans = 0
        self.last_rejection = None

    def finish_observation(self, state, window, screen, before, decision):
        """Accept a fresh observation of the whole goal, never a dispatch receipt."""
        steps = self.steps
        check = decision.goal_check
        if self.requires_review or check:
            check = check or GoalCheck(success_criteria=decision.completion_evidence,
                                       candidate_answer=decision.reason, foreground_app=decision.foreground_app,
                                       compare_with_before=bool(before))
            return self.check_goal(check, self.previous[1] if self.previous else None,
                                   observed_effect=decision.observed_effect)
        name = decision.foreground_app
        if name and (not state.package or self.apps.expected_package(name) != state.package):
            return self.replan("系统未确认目标应用在前台。")
        if state.package and self.foreground() != state.package:
            return self.replan("观察期间前台应用发生变化。")
        if window is not None and (not window or state.foreground_window(refresh=True) != window):
            return self.replan("观察期间焦点窗口发生变化。")
        self.remaining()
        if monotonic() - screen.captured_at > self.limits.max_observation_age_seconds:
            return self.replan("本轮截图已超过有效时间。")
        if steps.dispatched and self.previous and self.previous[1].captured_at >= screen.captured_at:
            return self.replan("尚未取得操作后的新截图。")
        if before and ((before.width, before.height) != (screen.width, screen.height)
                       or before.fingerprint == screen.fingerprint):
            return self.replan("对比操作前后的画面，还无法确认页面变化。")
        effect = decision.observed_effect
        evidence = decision.completion_evidence.strip()
        if steps.dispatched:
            if not effect or effect.number != steps.dispatched["number"] or not effect.evidence.strip():
                return self.replan("还没确认上一次操作后的页面状态。")
            if effect.outcome != "matched":
                return self.replan(steps.display_text(effect.evidence))
            evidence = effect.evidence.strip()
        if evidence.rstrip("。！.! ") in {"已完成", "已点击", "已发送", "已执行", "成功", "设备已接收操作"}:
            return self.replan("只看到了操作回执，尚未确认目标页面或状态。")
        steps.observe_dispatch(effect)
        steps.update("verified", evidence=evidence)
        return dict(status="completed", reason=steps.display_text(decision.reason))

    def bind_effect(self, decision, source, icon, check, target=None):
        """Select the verifier while the candidate and its source screen are still current."""
        move = decision.move
        if icon:
            return InputEffect(f"{icon.label}位于前台且页面可用。", partial(self.observe_icon, icon, source))
        initial = before_navigation(self, move.action) if move.action in NAVIGATION_TARGETS else None
        if initial == move.action:
            evidence = NAVIGATION_TARGETS[move.action]
            return InputEffect(evidence, lambda _: self.fact(evidence, action=move.action, dispatched=False), True)
        expected = check.success_criteria if check else (decision.expected_change or "").strip()
        request = None
        if move.action in {"tap", "text"}:
            request = ControlRequest(move.action, move.args.text if move.action == "text" else decision.target)
            if move.action == "text":
                target = bind_control(self.device, request, self.remaining, expected_package=source)
            if target and not expected:
                expected = "同一输入框内出现指定文字。" if move.action == "text" else "指定控件的状态或目标页面发生变化。"
        if initial is not None:
            expected = NAVIGATION_TARGETS[move.action]
        return InputEffect(
            expected or "在新画面中核对本次操作的效果。",
            partial(self.observe_input, move.action, initial, target, request, expected),
        )

    def observe_icon(self, icon, source, changes):
        self.apps.verify(icon, receipt="已点击应用入口。", icon_source=source, changes=changes)

    def observe_input(self, action, initial, target, request, expected, changes):
        evidence = None
        if initial is not None:
            evidence = navigation_effect(self, action, initial, changes)
        elif target is not None:
            self.steps.update("verifying")
            evidence = wait_for_control_effect(self.device, target, changes, self.remaining)
        elif not self.chat.live:
            changes.wait(min(.3, self.limits.settle_seconds, self.remaining()))
        if evidence:
            self.fact(evidence, action=action, **({"target": target.label} if target and action == "tap" else {}))
            if target and target.locally_actionable and request == self.control_request:
                return dict(status="completed", reason=request.answer)
        else:
            if initial is not None or target is not None:
                self.steps.update("executed", evidence="操作已发送，控件变化尚待核对。")
            self.steps.dispatched = self.steps.current.copy()
            self.steps.specific_expectation = bool(expected)
            self.context["pending_observation"] = dict(number=self.steps.current["number"], expected=expected or None)

    def announce(self, decision):
        if self.chat.on_step is None:
            self.chat.on_message(self.steps.display_text(decision.reason))

    def fact(self, evidence, *, dispatched=True, **identity):
        self.steps.update("verified", evidence=evidence, **({"effect": "matched"} if dispatched else {}))
        self.context.setdefault("tool_evidence", []).append(
            dict(number=self.steps.current["number"], evidence=evidence, **identity)
        )


def run_phone_turn(device, model, guard_model, settings, chat: PhoneChat):
    return Orchestrator(device, model, guard_model, settings, chat).run()
