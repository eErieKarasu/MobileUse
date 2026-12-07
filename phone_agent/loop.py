"""One visual decision at a time for an explicitly requested device conversation."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from time import monotonic

from pydantic import ValidationError

from mobile.adb import DeviceError
from mobile.ime import EditorBlock
from models.base import ModelError, ModelTimeout
from perception.screenshot import ScreenshotError
from phone_agent.actions import apply_move, check_input_frames, read_decision, return_home, review_candidate
from phone_agent.app_open import AppOpening, is_interface_target, requested_app
from phone_agent.changes import watch_changes
from phone_agent.control import ChatControl, ChatHalted
from phone_agent.decisions import PHONE_MODEL, SEARCH_ENTRY_MODEL, GoalCheck, PhoneDecision, is_home_request
from phone_agent.home_state import before_home, home_effect
from phone_agent.search import SearchEntryConflict, dispatch_xhs_entry, native_search_result, run_search, search_entry_source
from phone_agent.xhs_entry import XHS_PACKAGE
from phone_agent.search_visual import EditorConflict, native_bounds
from phone_agent.search_intent import SearchRequest, requested_search
from phone_agent.steps import TurnSteps, dispatch_input
from phone_agent.ui_actions import ControlRequest, bind_control, requested_control, try_control_request, wait_for_control_effect
from phone_agent.verification import verify_goal
from runtime.application import ApplicationAdapter, GenericRules
from runtime.policy import InvalidGeometry, SafetyPolicy, SafetyViolation
from safety.freshness import FreshnessViolation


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


@dataclass(frozen=True)
class InputEffect:
    expected: str
    observe: Callable
    already_satisfied: bool = False


class Orchestrator:
    """Own the goal, stage, receipts and time budget across local and visual decisions."""

    def __init__(self, device, model, guard, settings, chat):
        self.device, self.model, self.guard = device, model, guard
        self.chat, self.control = chat, chat.control
        self.limits = settings.limits
        self.deadline = monotonic() + self.limits.max_seconds
        self.steps = TurnSteps(chat.on_step, on_search_geometry=chat.on_search_geometry,
                               on_search_review_frame=chat.on_search_review_frame)
        self.policy = SafetyPolicy(settings.safety.min_confidence, adapter=ApplicationAdapter(GenericRules(), PHONE_MODEL))
        self.context = dict(goal=chat.goal, conversation=chat.history, actions=[], stage="goal",
                            extra_forbidden=settings.safety.extra_forbidden, _model_binding=PHONE_MODEL)
        self.apps = AppOpening(self)
        self.serial = getattr(getattr(device, "adb", None), "serial", None)
        self.search = requested_search(chat.goal)
        self.search_package = None
        self.search_check = None
        self.search_entry_source = None
        self.retry_entry_source = None
        self.search_entry_receipt = None
        self.entry_frame_id = None
        self.submitted = set()
        self.control_request = requested_control(chat.goal)
        self.previous = None
        self.repeated = self.replans = self.goal_replans = 0
        self.tools = {name: callable(getattr(device, name, None)) for name in ("tap", "swipe", "home", "back")}
        self.tools.update(launch_app=self.apps.has_launcher, screenshot=True, foreground_package=self.apps.can_observe,
                          text=bool(chat.text_input or callable(getattr(device, "type_ascii", None))),
                          search=callable(getattr(device, "read_ui_tree", None)) and
                          not any(rule.strip() for rule in settings.safety.extra_forbidden))
        self.context["tools"] = self.tools
        self.search_enabled = self.tools["search"]

    def remaining(self):
        self.control.check()
        seconds = self.deadline - monotonic()
        if seconds <= 0:
            raise ChatHalted("操作已达到本次时间上限。")
        return seconds

    def capture(self):
        self.remaining()
        return self.device.screenshot()

    def check_goal(self, check, before=None, *, dispatched=False, package=None, submitted=False, retry=True):
        self.steps.update("verifying")
        try:
            if check.foreground_app and not package:
                package = self.apps.expected_package(check.foreground_app)
            result = verify_goal(self.device, self.guard, goal_check=check, context=self.context,
                                 limits=self.limits, remaining=self.remaining, wait=self.control.wait, before=before,
                                 expected_package=package, submitted_search=submitted,
                                 on_loading=lambda evidence: self.steps.update("verifying", observation=evidence))
        except (DeviceError, ScreenshotError, ModelError, ValidationError) as exc:
            self.control.check()
            raise ChatHalted(("操作已发送。" if dispatched else "") + "未能取得有效的目标核验结果。") from exc
        self.remaining()
        if result.state == "ready":
            self.steps.update("verified", evidence=result.evidence, **({"effect": "matched"} if dispatched else {}))
            return dict(status="completed", reason=self.steps.display_text(result.answer))
        if result.state == "replan" and retry and not submitted:
            self.goal_replans += 1
            if self.goal_replans <= self.retry_limit(dispatched):
                self.steps.update("executed" if dispatched else "unverified", evidence=result.evidence)
                self.context["feedback"] = "完整目标尚未通过核验。" + result.evidence
                return None
        reason = ("" if retry else "操作已发送，暂时无法确认结果。") + self.steps.display_text(result.evidence)
        self.steps.update("unverified", evidence=reason)
        raise ChatHalted(reason)

    def retry_limit(self, input_allowed):
        return self.limits.max_replans if input_allowed else min(1, self.limits.max_replans)

    def replan(self, reason):
        is_input = self.steps.current["action"] != "finish"
        outcome = "这一步未执行。" if is_input else "本次未能核验结果。"
        self.steps.update("skipped", evidence=reason + outcome)
        self.replans += 1
        if self.replans > self.retry_limit(is_input):
            receipt = "此前已向设备发出操作。" if self.context["actions"] else ""
            raise ChatHalted(receipt + reason + outcome + "已停止重试。")
        self.context["feedback"] = reason + outcome + "请根据新截图重新判断。"

    def clear_pending(self):
        self.previous = self.steps.dispatched = None
        self.context.pop("pending_observation", None)
        self.context.pop("feedback", None)
        self.replans = 0

    def verify_retry_entry(self, current, entry):
        if self.retry_entry_source is not None and (not entry or current != self.retry_entry_source):
            raise ChatHalted("再次定位未能确认先前的同一搜索入口，已停止点击。")

    def record_entry_effect(self, effect, evidence):
        if self.search_entry_receipt:
            row = self.search_entry_receipt
            self.steps.emit({**row, "effect": effect, "evidence": row["evidence"] + evidence})
            if self.entry_frame_id:
                self.steps.record_geometry(dict(stage="SEARCH_ENTRY_EFFECT", source="search_execution",
                                                source_review_frame_id=self.entry_frame_id, effect=effect))
                self.entry_frame_id = None
            self.search_entry_receipt = None

    def retry_unchanged_entry(self, prior):
        if (not prior or not prior.control or not prior.window or prior.page_signature is None
                or self.foreground() != prior.package):
            return False
        window = self.device.foreground_window(prior.package)
        if window != prior.window:
            return False
        try:
            current = search_entry_source(self.device, prior.package, prior.point, window, self.remaining,
                                          bounds=native_bounds(prior.control))
        except SearchEntryConflict:
            # A covered or repurposed entry no longer qualifies for a second tap.
            return False
        if current != prior:
            return False
        self.record_entry_effect("mismatch", "复查时原窗口仍显示同一入口，尚未进入编辑页。")
        if self.retry_entry_source is not None or self.limits.max_replans < 1:
            raise ChatHalted("设备已接收点击，但仍显示原搜索入口，未打开搜索编辑页。")
        self.retry_entry_source = prior
        reason = "点击后仍显示原页面的同一搜索入口，尚未进入编辑页。"
        self.steps.update("unverified", evidence=reason)
        self.context["feedback"] = reason + "请根据新截图重新定位该入口。"
        self.context["stage"] = "locate_search_entry"
        self.tools["search"] = False
        return True

    def search_step(self, *, after_entry=False, source=None):
        search, package = self.search, self.search_package
        self.context["stage"] = "search_editor" if after_entry else "search"
        self.steps.update("reviewing", action="search", title="搜索关键词", expected="显示指定关键词的搜索结果页。")
        if after_entry and source != package:
            reason = "激活搜索框后未能确认目标应用仍在前台。"
            self.steps.update("unverified", evidence=reason)
            raise ChatHalted(reason)
        entry_source, self.search_entry_source = self.search_entry_source, None
        action_count = len(self.context["actions"])
        try:
            outcome = run_search(self.device, package=package, query=search.query, chat=self.chat, context=self.context,
                                 steps=self.steps, remaining=self.remaining, serial=self.serial,
                                 guard=self.guard, limits=self.limits, after_entry=after_entry, changes=self.changes,
                                 entry_source=entry_source if after_entry else None)
        except EditorConflict as exc:
            if after_entry and len(self.context["actions"]) == action_count and exc.detail is EditorBlock.NULL_FIELD:
                if self.retry_unchanged_entry(entry_source):
                    return None
                self.record_entry_effect("unclear", "点击后 Android 仍未报告接收文字的输入框。")
                reason = "已点击搜索入口，但 Android 仍未报告接收文字的输入框，尚未确认进入搜索编辑页。"
                self.steps.update("unverified", evidence=reason)
                raise ChatHalted(reason) from exc
            raise
        if after_entry and outcome.submitted:
            self.record_entry_effect("matched", "已在目标应用的搜索框中核对完整关键词。")
        if outcome.dispatched:
            self.clear_pending()
        self.context["feedback"] = outcome.evidence
        if not outcome.submitted:
            if outcome.query_entered or after_entry or outcome.dispatched:
                self.steps.update("unverified", evidence=outcome.evidence)
                raise ChatHalted(outcome.evidence)
            self.steps.update("skipped", evidence=outcome.evidence)
            self.context["stage"] = "locate_search_entry"
            self.tools["search"] = False
            return None
        self.submitted.add((package, search.query))
        self.retry_entry_source = None
        self.steps.update("executed", evidence=outcome.evidence)
        self.tools["search"] = self.search_enabled
        self.context["stage"] = "search_results"
        self.steps.update("verifying")
        evidence = self.changes.wait_until(partial(native_search_result, self.device, package, search.query, self.remaining),
                                           timeout=min(3.0, self.limits.settle_seconds))
        if evidence:
            self.steps.update("verified", evidence=evidence, effect="matched")
        if search.whole_goal:
            if evidence:
                return dict(status="completed", reason=evidence)
            check = GoalCheck(success_criteria="目标应用已显示原词的结果列表或明确的空结果页。输入框、历史或联想词不足以确认完成。",
                              candidate_answer="已完成搜索并显示结果页。", foreground_app=package)
            return self.check_goal(check, package=package, dispatched=True, submitted=True)
        self.context["stage"] = "goal"
        if self.search_check:
            return self.check_goal(*self.search_check, dispatched=True)
        if not evidence:
            self.steps.update("executed", evidence=outcome.evidence)
        self.context["feedback"] += "请继续完成用户指令中的其余要求。"

    def start(self):
        goal = self.chat.goal
        if is_home_request(goal):
            self.context["stage"] = "home"
            return return_home(self)
        name = requested_app(goal)
        if name:
            # A compact command can also be the exact installed label of a single app.
            task = self.apps.resolve_requested(name)
            if task.package or (not self.search and not is_interface_target(name)):
                self.context["stage"] = "launch_app"
                return self.apps.open(task)
            if not self.search:
                self.context["unresolved_app_names"] = [name]
        if self.control_request:
            return try_control_request(self, self.control_request)
        if self.search and self.search_enabled:
            self.steps.input_texts.add(self.search.query)
            if self.search.app_name:
                task = self.apps.resolve_requested(self.search.app_name)
                self.search_package = task.package
                if self.search.whole_goal and self.apps.can_launch(task):
                    self.apps.open(task)
            else:
                self.search_package = self.apps.current_package()
            if self.search.whole_goal and self.search_package:
                self.context["stage"] = "search"

    def run(self):
        with self.steps.track(self.control), self.control.own_device(self.device):
            self.device.set_deadline(self.deadline)
            with watch_changes(self.device, self.control, self.remaining) as self.changes:
                return self._run_steps()

    def _run_steps(self):
        result = self.start()
        if result:
            return result
        number = int(self.steps.current.get("status") == "verified")
        idle_search_rounds = 0
        for _ in range(number, self.limits.max_steps):
            row = self.steps.current
            if row.get("action") != "finish" or row.get("status") not in {"skipped", "unverified"}:
                number += 1
            self.steps.begin(number)
            self.remaining()
            stage = self.context["stage"]
            source = self.foreground()
            retry_xhs_entry = stage == "locate_search_entry" and source == self.search_package == XHS_PACKAGE
            if stage == "search_editor" or retry_xhs_entry or (stage == "search" and source in {None, self.search_package}):
                result = self.search_step(after_entry=stage == "search_editor", source=source)
                if result:
                    return result
                if self.context["stage"] != "locate_search_entry":
                    continue
                # A failed read-only probe has no input receipt to preserve.
                # Locate the entry in the same round and refresh its source.
                self.steps.begin(number)
                source = self.foreground()
            self.context["foreground_package"] = source
            searching = self.context["stage"] in {"search", "locate_search_entry"}
            receipts_before = len(self.context["actions"])
            result = self.visual_step(source)
            if result:
                return result
            if searching and len(self.context["actions"]) == receipts_before:
                idle_search_rounds += 1
                if idle_search_rounds > self.limits.max_replans:
                    raise ChatHalted("未能定位目标应用的搜索入口，已停止重试。")
            else:
                idle_search_rounds = 0
        raise ChatHalted("操作已达到本次步数上限。")

    def foreground(self):
        if self.context["stage"] in {"search", "locate_search_entry", "search_editor"}:
            return self.apps.current_package()
        return self.device.foreground_package() if self.apps.can_observe else None

    def entry_model_failure(self, phase, error):
        self.remaining()
        if isinstance(error, ModelError):
            reason = f"{phase}时视觉模型请求失败。"
            if not error.retryable:
                self.steps.update("unverified", evidence=reason)
                raise ChatHalted(reason) from error
        else:
            reason = f"{phase}时模型回复格式无效。"
        # Re-enter the loop before any input. Both package and frames are read anew.
        return self.replan(reason)

    def visual_step(self, source):
        finding_entry = self.context["stage"] == "locate_search_entry"
        locating = finding_entry and source and source == self.search_package
        plan_context = self.context
        if finding_entry:
            self.steps.update("reviewing", title="定位搜索入口", observation=self.context.get("feedback", ""))
        if locating and not self.context.get("pending_observation"):
            plan_context = dict(self.context, _model_binding=SEARCH_ENTRY_MODEL)
            if source == XHS_PACKAGE:
                plan_context["entry_localization"] = "指出搜索入口的大致区域即可，宿主会在最新截图中测量实际点击位置。"
        xhs_window = getattr(self.device, "foreground_window", None) if locating and source == XHS_PACKAGE else None
        window_before_plan = xhs_window(source) if callable(xhs_window) else None
        reference = self.capture()
        try:
            reply = self.model.decide(reference, plan_context, self.remaining())
            self.remaining()
            if reply.coordinate_space not in {"original_pixel", "normalized_1000"}:
                raise ChatHalted("模型返回了无法识别的屏幕坐标。")
            # Normalize compact entry plans and older full replies to the same policy contract.
            decision = read_decision(PhoneDecision, reply, reference)
        except (ValidationError, ModelError) as exc:
            if finding_entry:
                return self.entry_model_failure("定位搜索入口", exc)
            raise
        steps, move = self.steps, decision.move
        local_entry = locating and source == XHS_PACKAGE and move.action == "tap" and decision.tap_purpose != "navigation"
        proposal = decision
        if local_entry and decision.target_bounds:
            # The planner supplies a region. Its proposed pixel is never a dispatch coordinate.
            box = decision.target_bounds
            centered = move.model_copy(update={"args": move.args.model_copy(update={
                "x": (box.left + box.right) // 2, "y": (box.top + box.bottom) // 2})})
            proposal = decision.model_copy(update={"move": centered})
        steps.candidate(decision)
        if move.action == "stop":
            steps.update("interrupted", evidence="已按规划停止操作。")
            return dict(status="stopped", reason=steps.display_text(decision.reason))
        try:
            self.policy.validate(proposal, reference)
        except InvalidGeometry:
            if locating and move.action == "tap":
                return self.replan("搜索入口的点击坐标或控件边界无效。")
            raise
        if finding_entry and not (locating and move.action == "tap" and decision.tap_purpose != "navigation"
                                  and not decision.opens_app):
            self.verify_retry_entry(None, False)
        whole_search = self.search and self.search.whole_goal and self.search_enabled
        search_pending = self.search_package and (whole_search or self.context["stage"] in {"locate_search_entry", "search_editor"})
        if search_pending and move.action == "text":
            if move.args.text != self.search.query:
                return self.replan("请核对目标应用和原搜索词。")
            return self.search_step(after_entry=True, source=source or self.apps.current_package())
        if search_pending and move.action == "finish":
            return self.replan("需要先核对原搜索词、提交回执和结果页。")
        check = None if search_pending else decision.goal_check
        if move.action == "finish" and check:
            return self.check_goal(check, self.previous[1] if self.previous else None)
        if move.action == "launch_app":
            task = self.apps.resolve(move.args.app_name)
            if search_pending and source and task.package == source:
                return self.replan("这个应用已在前台，请定位目标应用的搜索入口。")
            if not self.apps.can_launch(task):
                self.context["visual_app_hint"] = dict(name=task.name, direct_launch_available=False)
                return self.replan("系统启动工具无法唯一定位这个应用，请根据当前画面选择可见入口。")
            self.apps.open(task, decision)
            self.clear_pending()
            if whole_search and task.name == self.search.app_name:
                self.search_package, self.context["stage"] = task.package, "search"
            if check:
                return self.check_goal(check, reference, dispatched=bool(steps.current.get("effect")))
            return None
        if move.action == "search":
            name, query = move.args.app_name, move.args.query
            if (not self.tools["search"] or query not in self.chat.goal or (name and name not in self.chat.goal)
                    or (whole_search and (name, query) != (self.search.app_name, self.search.query))):
                return self.replan("搜索工具无法按本次指令绑定应用和关键词。")
            package = self.apps.expected_package(name) if name else source
            if not name and self.search and not self.search.app_name:
                package = self.search_package
            if not package or package != source or (package, query) in self.submitted:
                return self.replan("未确认待搜索的目标应用在前台，或该搜索已经提交。")

        # The locator was asked for the entry. Older replies omit tap_purpose;
        # their tap must pass the same entry-specific independent review.
        entry = finding_entry and move.action == "tap" and decision.tap_purpose != "navigation"
        if entry and not locating:
            if not decision.opens_app or decision.tap_purpose == "search_entry":
                return self.replan("未确认搜索入口属于目标应用，请重新定位。")
            entry = False  # A launcher icon is reviewed as an app launch.
        if entry and local_entry and not decision.opens_app:
            current, self.entry_frame_id = dispatch_xhs_entry(
                self.device, self.chat, steps, self.context, self.remaining, reference=reference,
                plan=(reply, decision), window=window_before_plan,
                max_age=self.limits.max_observation_age_seconds)
            steps.observe_dispatch(decision.observed_effect)
            self.clear_pending()
            self.enter_search_editor(current, self.changes)
            return None
        icon = None
        if move.action == "tap" and decision.opens_app and self.apps.can_observe:
            if locating:
                return self.replan("目标应用已在前台，请核对当前页面中的控件。")
            icon = self.apps.resolve(decision.opens_app)
        purpose = move.action
        if icon:
            purpose = "launch_app"
        elif locating and move.action == "tap":
            purpose = "search_entry" if entry else "navigation"
        window_reader = getattr(self.device, "foreground_window", None) if entry else None
        window = window_reader(source) if callable(window_reader) else None
        prior = None
        if entry:
            record_entry = partial(steps.record_search_entry, reference, reply, decision)
            if window == b"" or self.foreground() != source:
                record_entry("rejected", failure_reason="entry_window_unconfirmed")
                return self.replan("审查前无法确认目标应用的搜索窗口。")
            try:
                prior = search_entry_source(self.device, source, (move.args.x, move.args.y), window, self.remaining,
                                            bounds=decision.target_bounds)
            except SearchEntryConflict as exc:
                evidence = exc.evidence
                if evidence:
                    self.context["rejected_search_entry"] = evidence
                record_entry("rejected", failure_reason="android_entry_conflict", window_evidence=evidence)
                return self.replan(str(exc))
            try:
                self.verify_retry_entry(prior, True)
            except ChatHalted:
                record_entry("rejected", control=prior.control, failure_reason="retry_target_changed")
                raise
            if prior.control is not None:
                x, y = prior.point
                move = move.model_copy(update={"args": move.args.model_copy(update={"x": x, "y": y})})
                decision = decision.model_copy(update={"move": move})
                self.policy.validate(decision, reference)
        try:
            reviewed = self.capture()
        except (ScreenshotError, DeviceError, ChatHalted):
            if entry:
                record_entry("unconfirmed", control=prior.control, failure_reason="review_capture_unavailable")
            raise
        if (reference.width, reference.height) != (reviewed.width, reviewed.height):
            if entry:
                # The new dimensions were observed before a verifier was invoked.
                record_entry("rejected", control=prior.control, failure_reason="review_dimensions_changed")
            return self.replan("屏幕尺寸或方向已改变。")
        review_context = dict(self.context, action_purpose=purpose, _reference_screen=reference)
        if entry:
            record_entry = partial(record_entry, review_candidate_point=[decision.move.args.x, decision.move.args.y])
        review_input = None

        def review_time_left():
            nonlocal review_input
            timeout = self.remaining()
            # review_candidate invokes the verifier immediately after its first budget check.
            review_input = reviewed
            return timeout
        try:
            guard = review_candidate(self.guard, reviewed, decision, review_context, review_time_left if entry else self.remaining)
        except ChatHalted:
            if entry:
                record_entry("unconfirmed", review_screen=review_input, control=prior.control, failure_reason="review_interrupted")
            raise
        except (ValidationError, ModelError, TimeoutError) as exc:
            if not entry:
                raise
            failure = "review_unavailable"
            if isinstance(exc, (TimeoutError, ModelTimeout)):
                failure = "review_timeout"
                if isinstance(exc, TimeoutError):
                    exc = ModelTimeout("Search entry review timed out", retryable=True)
            elif isinstance(exc, ValidationError):
                failure = "invalid_review"
            record_entry("unconfirmed", review_screen=review_input, control=prior.control, failure_reason=failure)
            return self.entry_model_failure("复核搜索入口", exc)
        steps.current["review"] = guard.reason
        if entry or move.action == "finish":
            changed = not guard.same_page or not guard.target_unchanged
            if entry and changed and guard.screen_safe and not guard.risks and guard.resource == "none":
                record_entry("rejected", review_screen=reviewed, control=prior.control, failure_reason="reviewed_target_changed")
                return self.replan("独立审查发现页面或搜索入口的位置已改变。")
            try:
                self.policy.validate_guard(guard)
            except SafetyViolation:
                if entry:
                    record_entry("rejected", review_screen=reviewed, control=prior.control, failure_reason="review_rejected")
                raise
            if monotonic() - reviewed.captured_at > self.limits.max_observation_age_seconds:
                if entry:
                    record_entry("rejected", review_screen=reviewed, control=prior.control, failure_reason="review_expired")
                return self.replan("本轮核验截图已超过有效时间。")
            if changed:
                return self.replan("独立审查发现页面或任务相关的证据已改变。")
        if entry and guard.resource != "none":
            record_entry("rejected", review_screen=reviewed, control=prior.control, failure_reason="entry_resource_requested")
            return self.replan("独立审查未确认这是无需消耗资源的搜索入口。")
        if move.action == "finish":
            if not guard.completion_verified:
                steps.update("unverified", evidence="独立审查未能确认完成结果。")
                raise ChatHalted("还无法从当前画面确认操作结果。")
            steps.observe_dispatch(decision.observed_effect)
            steps.update("verified", evidence=decision.completion_evidence)
            return dict(status="completed", reason=steps.display_text(decision.reason))

        effect = self.bind_effect(decision, source, prior, icon, check)
        latest = reviewed
        if not entry:
            latest = self.capture()
            try:
                check_input_frames(reference, reviewed, latest, decision, guard, self.limits)
            except FreshnessViolation as exc:
                return self.replan(exc.user_reason)
            self.policy.validate_guard(guard)
        steps.observe_dispatch(decision.observed_effect)
        self.context.pop("pending_observation", None)
        self.context.pop("feedback", None)
        if move.action == "search":
            self.search, self.search_package = SearchRequest(name, query, bool(whole_search)), package
            self.search_check = (check, reference) if check else None
            return self.search_step()

        dispatched = False
        if effect.already_satisfied:
            effect.observe(None)
        elif move.action == "wait":
            steps.update("executing")
            self.announce(decision)
            self.control.wait(min(move.args.seconds, self.remaining()))
            steps.update("executed", evidence="本次等待已结束。")
        else:
            self.check_repeat(move, latest)
            self.announce(decision)
            if move.action == "tap" and self.chat.on_target:
                self.chat.on_target(latest, move.args.x, move.args.y, decision.target_bounds, serial=self.serial)
            rejection = "输入前，无法确认原来的前台应用。"
            window_evidence = None
            def source_current():
                nonlocal rejection, window_evidence
                if (icon and not source) or (source and self.foreground() != source):
                    return False
                if entry:
                    try:
                        current = search_entry_source(self.device, source, prior.point, window, self.remaining,
                                                      bounds=decision.target_bounds)
                    except SearchEntryConflict as exc:
                        rejection = str(exc)
                        window_evidence = exc.evidence
                        return False
                    self.verify_retry_entry(current, True)
                    if prior.control is not None and current.control != prior.control:
                        rejection = "派发前搜索入口控件已改变，需重新定位。"
                        return False
                    if callable(window_reader) and window_reader(source) != window:
                        rejection = "搜索入口的焦点窗口已改变，需重新定位。"
                        return False
                    if monotonic() - reviewed.captured_at > self.limits.max_observation_age_seconds:
                        rejection = "派发前搜索入口的审查截图已超过有效时间。"
                        return False
                return True
            receipt = "设备已接收操作。"
            if entry:
                box = decision.target_bounds
                receipt = (f"设备已接收入口点击。原图 {latest.width}×{latest.height} 像素，"
                           f"点击点 ({move.args.x}, {move.args.y})，"
                           f"定位框从 ({box.left}, {box.top}) 到 ({box.right}, {box.bottom})。")
            dispatched = dispatch_input(self.control, self.remaining, steps, self.context,
                                        partial(apply_move, self.device, move, self.chat, self.serial),
                                        move=move.model_dump(), target=decision.target, expected=effect.expected,
                                        receipt=receipt, purpose=purpose, observation=decision.observation,
                                        validate=source_current)
            if not dispatched:
                if entry:
                    if window_evidence:
                        self.context["rejected_search_entry"] = window_evidence
                    record_entry("rejected", review_screen=reviewed, control=prior.control,
                                 failure_reason="pre_dispatch_check", window_evidence=window_evidence)
                return self.replan(rejection)
            if entry:
                self.context.pop("rejected_search_entry", None)
                self.entry_frame_id = record_entry("dispatched", review_screen=reviewed, control=prior.control,
                                                   dispatch_point=[move.args.x, move.args.y])
            self.previous = move, latest
            result = effect.observe(self.changes)
            if result:
                return result
            if locating and not entry:
                self.context["stage"] = "search"
                self.tools["search"] = self.search_enabled
        self.replans = 0
        if check and not entry:
            return self.check_goal(check, latest, dispatched=dispatched)

    def bind_effect(self, decision, source, entry_source, icon, check):
        """Select the verifier while the candidate and its source screen are still current."""
        move = decision.move
        if icon:
            return InputEffect(f"{icon.label}位于前台且页面可用。", partial(self.observe_icon, icon, source))
        initial = before_home(self) if move.action == "home" else None
        if initial == "home":
            return InputEffect("系统桌面已在前台。", lambda _: self.fact("系统桌面已在前台。", action="home", dispatched=False), True)
        expected = check.success_criteria if check else (decision.expected_change or "").strip()
        request = target = None
        if move.action in {"tap", "text"}:
            request = ControlRequest(move.action, move.args.text if move.action == "text" else decision.target)
            point = (move.args.x, move.args.y) if move.action == "tap" else None
            if entry_source is not None:
                return InputEffect("目标应用出现可核对焦点和内容的搜索框。", partial(self.enter_search_editor, entry_source))
            target = bind_control(self.device, request, self.remaining, point=point, expected_package=source)
            if target and not expected:
                expected = "同一输入框内出现指定文字。" if move.action == "text" else "指定控件的状态或目标页面发生变化。"
        if initial is not None:
            expected = "系统桌面已在前台。"
        return InputEffect(expected or "在新画面中核对本次操作的效果。",
                           partial(self.observe_input, move.action, initial, target, request, expected))

    def enter_search_editor(self, source, changes):
        self.search_entry_source = source
        self.search_entry_receipt = self.steps.current.copy()
        self.context["stage"] = "search_editor"

    def observe_icon(self, icon, source, changes):
        self.apps.verify(icon, receipt="已点击应用入口。", icon_source=source, changes=changes)
        if self.search_enabled and self.search and self.search.whole_goal and icon.name == self.search.app_name:
            self.search_package = self.apps.expected_package(icon.name)
            self.context["stage"] = "search" if self.search_package else "goal"

    def observe_input(self, action, initial, target, request, expected, changes):
        evidence = None
        if initial is not None:
            evidence = home_effect(self, initial, changes)
        elif target is not None:
            self.steps.update("verifying")
            evidence = wait_for_control_effect(self.device, target, changes, self.remaining)
        else:
            changes.wait(min(self.limits.settle_seconds, self.remaining()))
        if evidence:
            self.fact(evidence, action=action)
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
        self.context.setdefault("tool_evidence", []).append(dict(number=self.steps.current["number"], evidence=evidence, **identity))

    def check_repeat(self, move, latest):
        if self.previous and self.previous[0] == move and self.previous[1].difference(latest) <= self.limits.unchanged_threshold:
            self.repeated += 1
            if move.action == "text" or self.repeated >= self.limits.max_no_effect_attempts:
                self.steps.update("blocked", evidence="画面没有明显变化，已阻止重复操作。")
                raise ChatHalted("画面没有出现预期变化，我已停止重复操作。")
        else:
            self.repeated = 0


def run_phone_turn(device, model, guard_model, settings, chat: PhoneChat):
    return Orchestrator(device, model, guard_model, settings, chat).run()
