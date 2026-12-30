"""Phone tools bound to one authorized turn. Each input has its own result check."""
from functools import partial

from perception.freshness import FreshnessViolation
from phone_agent.actions import apply_move, check_input_frames, review_candidate
from phone_agent.control import ChatHalted
from phone_agent.decisions import GoalCheck, PhoneDecision, TextArgs, TextInput
from phone_agent.home_state import NAVIGATION_TARGETS, before_navigation, navigation_effect
from phone_agent.search_controls import is_native_result
from phone_agent.search_visual import native_bounds, native_editor_value, searched_field_role
from phone_agent.skill import SkillContext, SkillResult
from phone_agent.ui_actions import wait_for_control_effect
from phone_agent.ui_evidence import bind_text, bind_ui_control, sensitive_action
from runtime.policy import SafetyViolation


class PhoneTools:
    """Keep raw UI nodes local. Never reuse a coordinate supplied by a previous step."""

    def __init__(self, ctx: SkillContext, apps, search, policy, package):
        self.ctx, self.apps, self.search = ctx, apps, search
        self.policy = policy
        self.package = package
        self.editor = None

    def _verified(self, evidence):
        self.ctx.steps.update("verified", evidence=evidence, effect="matched")
        return SkillResult("success", evidence)

    def open_app(self, task):
        result = self.apps.open(task)
        self.package = task.package
        self.editor = None
        return SkillResult("success", result["reason"])

    def screen(self):
        state = self.ctx.screen_state(self.package)
        tree, _ = state.ui_tree()
        if (not tree or tree.sole_package != self.package or self.package == "com.android.systemui"
                or state.foreground_window() == b""):
            raise ChatHalted("无法确认原应用的前台窗口和控件，已停止后续操作。")
        return state, tree

    @staticmethod
    def _editor_id(state, node):
        # The keyboard can resize the field. An identical id/path in a new
        # dialog must not inherit the preceding focus or text verification.
        return state.foreground_window(), node.package, node.resource_id, node.path

    def _dispatch(self, send, *, action, target, expected, validate, args=None):
        sent = self.ctx.dispatch(send, move=dict(action=action, args=args or {}), target=target,
                                 expected=expected, validate=validate)
        if not sent:
            reason = "派发前目标或窗口已改变，未执行该操作及后续步骤。"
            self.ctx.steps.update("skipped", evidence=reason)
            raise ChatHalted(reason)
        self.ctx.steps.update("verifying")

    def _review_navigation(self, target):
        """An arbitrary label such as '下一步' could also confirm an order."""
        ctx = self.ctx
        decision = PhoneDecision(
            move=dict(action="tap", args=dict(x=target.x, y=target.y)), target=target.label,
            target_bounds=native_bounds(target.node), tap_purpose="navigation", risks=[], confidence=1.0,
            observation="已定位唯一原生控件。", reason="进入指定页面。", completion_evidence="",
        )
        screen = ctx.capture()
        self.policy.validate(decision, screen)
        guard = review_candidate(ctx.guard, screen, decision, ctx.context, ctx.remaining)
        self.policy.validate_guard(guard)
        if not (guard.navigation_only and guard.resource == "none" and guard.same_page and guard.target_unchanged):
            raise SafetyViolation("Unconfirmed navigation")
        ctx.steps.current["review"] = guard.reason
        try:
            check_input_frames(screen, screen, ctx.capture(), decision, guard, ctx.limits, navigation=True)
        except FreshnessViolation as exc:
            raise ChatHalted(exc.user_reason) from exc

    def tap_ui(self, selector):
        ctx = self.ctx

        def locate():
            state, tree = self.screen()
            target = bind_ui_control(tree, self.package, selector)
            return (state, target) if target else None

        # A launch receipt can precede the first frame containing the requested control.
        match = ctx.changes.wait_until(locate, timeout=ctx.limits.settle_seconds)
        if not match or sensitive_action(match[1].label):
            raise ChatHalted("未能定位唯一、安全的目标控件，已停止点击。")
        state, target = match
        focus = target.role == "focus"
        self.editor = self._editor_id(state, target.node) if focus else None
        if focus and target.node.focused:
            return self._verified("目标输入框已获得焦点。")
        if target.role == "selected":
            return self._verified("目标选项已选中。")
        if not focus and not target.locally_actionable:
            self._review_navigation(target)

        def validate():
            latest, current = self.screen()
            return (latest.foreground_window() == state.foreground_window()
                    and bind_ui_control(current, self.package, selector) == target)

        expected = "目标输入框获得焦点。" if focus else "目标控件已选中或已进入对应页面。"
        self._dispatch(partial(ctx.device.tap_ui_target, target.x, target.y), action="tap",
                       args=dict(x=target.x, y=target.y), target=selector, expected=expected, validate=validate)
        evidence = wait_for_control_effect(ctx.device, target, ctx.changes, ctx.remaining)
        if not evidence:
            raise ChatHalted("点击已发送，尚未确认目标控件的变化，已停止后续操作。")
        return self._verified(evidence)

    def type_text(self, text, *, require_focus_step=False, for_search=False):
        ctx = self.ctx
        state, tree = self.screen()
        target = bind_text(tree, self.package, text)
        if (not target or target.node.editable is False or native_editor_value(target.node) != ""
                or (require_focus_step and self.editor != self._editor_id(state, target.node))):
            raise ChatHalted("无法确认目标输入框已聚焦且为空，未写入文字。")
        if for_search and searched_field_role(tree, target.node) != "search":
            raise ChatHalted("无法确认是搜索框，未输入文字或提交。")

        def validate():
            latest, current = self.screen()
            return (latest.foreground_window() == state.foreground_window()
                    and bind_text(current, self.package, text) == target)

        move = TextInput(action="text", args=TextArgs(text=text))
        self._dispatch(partial(apply_move, ctx.device, move, ctx.chat, ctx.serial), action="text",
                       target="输入文字", expected="同一输入框显示完整原文。", validate=validate)
        evidence = wait_for_control_effect(ctx.device, target, ctx.changes, ctx.remaining)
        if not evidence:
            raise ChatHalted("已输入文字，未能在同一输入框核对正文，已停止后续操作。")
        self.editor = self._editor_id(state, target.node)
        return self._verified(evidence)

    def _enter_search(self, query):
        ctx = self.ctx
        state, tree = self.screen()
        target = bind_text(tree, self.package, query)
        if (not target or self.editor != self._editor_id(state, target.node) or native_editor_value(target.node) != query
                or searched_field_role(tree, target.node) != "search"):
            raise ChatHalted("提交前搜索框或正文已改变，已停止提交。")
        evidence = is_native_result(tree, self.package, query)
        if not evidence:
            window = state.foreground_window()
            send = ctx.device.prepare_bound_ime_search(self.package, query, target.node)
            if not send:
                raise ChatHalted("未识别到对应的键盘搜索动作，未发送回车。")
            self._dispatch(send, action="ime_search", target="使用键盘搜索",
                           expected="显示原词对应的结果列表或空结果页。",
                           validate=lambda: (state.foreground_package(refresh=True) == self.package
                                             and state.foreground_window(refresh=True) == window))
        return self.search.verify_result(ctx, self.package, query, evidence or "已通过键盘提交搜索。", evidence)

    def press(self, key, *, query=None):
        ctx = self.ctx
        if key == "enter":
            return self._enter_search(query)
        if key == "back":
            state, _ = self.screen()
            before = ctx.capture()
            window = state.foreground_window()
            self._dispatch(ctx.device.back, action=key, target="返回上一层", expected="返回到之前的页面。",
                           validate=lambda: (state.foreground_package(refresh=True) == self.package
                                             and state.foreground_window(refresh=True) == window))
            ctx.changes.wait(min(.3, ctx.limits.settle_seconds))
            check = GoalCheck(success_criteria="与操作前相比，已退回上一层界面。", candidate_answer="已返回上一层。",
                              compare_with_before=True)
            result = ctx.verify_goal(check, before, dispatched=True, skill_call=dict(name="press", key=key))
            return SkillResult("success", result["reason"])
        expected = NAVIGATION_TARGETS[key]
        initial = before_navigation(ctx, key)
        if initial == key:
            return self._verified(expected)
        if initial is None:
            raise ChatHalted("无法读取系统导航状态，未发送按键。")
        self._dispatch(getattr(ctx.device, key), action=key, target=ctx.steps.current["title"], expected=expected,
                       validate=lambda: self.apps.current_package() == self.package)
        evidence = navigation_effect(ctx, key, initial, ctx.changes)
        if not evidence:
            raise ChatHalted("按键已发送，无法确认目标界面。")
        return self._verified(evidence)
