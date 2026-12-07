"""Navigate to a batch receipt while retaining the original pending submission."""
from .autonomy import ActionCost, AutonomousDecision
from .gacha_batch_animation import BATCH_ANIMATION
from tasks.graph import Node
from tasks.workflow import WorkflowViolation, validate_target_continuity


_SKIP = Node("skip_animation", BATCH_ANIMATION, "tap", "跳过当前抽卡动画",
             target="batch_animation_skip", label="快进", next=("return_batch",))


def _animation_card(observation, count):
    progress = next((element for element in observation.elements if element.key == "batch_animation_progress"), None)
    if progress is None or progress.attributes.get("total") != str(count):
        return None
    index = progress.attributes.get("index", "")
    return int(index) if index in {str(number) for number in range(1, count + 1)} else None


class BatchRecovery:
    def _can_skip_clip(self, submission, card):
        skips = submission.get("animation_skips", [])
        if not skips:
            return True
        if len(skips) >= submission["count"] or skips[-1]["dispatch_status"] != "runtime_returned":
            return False
        previous = skips[-1].get("card_index") or self.animation_baseline_card
        if card is not None:
            if any(skip.get("card_index", 0) >= card for skip in skips):
                return False
            if previous is not None:
                return card > previous
        return self.animation_skip_released

    def _animation_decision(self, observation):
        submission = self.submissions.get(self.category_in_flight)
        pending = self.session.pending
        if (not submission or submission.get("receipt") or not pending
                or submission.get("action_id") != pending["id"] or pending["operation"] != "free_gacha"
                or pending["dispatch_status"] != "runtime_returned" or not self._matches(_SKIP, observation)):
            return None
        card = _animation_card(observation, submission["count"])
        if not self._can_skip_clip(submission, card):
            # After an unnumbered clip, the first readable cursor establishes
            # a baseline. Only a later advance identifies a new card.
            if self.animation_baseline_card is None:
                self.animation_baseline_card = card
            return None
        self.animation_reference = observation
        return self._decision(_SKIP, observation)

    def receipt_navigation(self, observation):
        # A visible black transition between clips can separate two presentations
        # of the same control. An unclassified or obscured button alone cannot.
        if (observation.classified_scene == "unknown" and
                any(element.key == "batch_animation_controls_blank" for element in observation.elements)):
            self.animation_skip_released = True
        if observation.classified_scene == BATCH_ANIMATION:
            decision = self._animation_decision(observation)
            expected = "重新观察动画或抽取结果页，核验本次抽取回执"
        elif self.recovering_submission:
            if self.recovery_navigator is None:
                from .gacha_recovery import RecoveryNavigator
                self.recovery_navigator = RecoveryNavigator(self.observer, self.category_in_flight)
                if self.recovery_snapshot is not None:
                    self.recovery_navigator.restore(self.recovery_snapshot)
            decision = self.recovery_navigator.step(observation)
            expected = "到达原提交分类或可核验的抽取结果页，不执行任何新抽取"
        else:
            return None
        if decision is None:
            return None
        action = decision.move.action
        return AutonomousDecision.model_validate({**decision.model_dump(), "plan": None,
            "operation": {"wait": "observe", "stop": "none"}.get(action, "navigation"),
            "cost": ActionCost(premium_currency=None, tickets=None, money_minor=None,
                draw_count=0, free_remaining=None, scope_id=None, visible_evidence="").model_dump(),
            "previous_effect": dict(action_id=self.session.pending["id"], outcome="no_effect",
                                    subgoal_complete=False, evidence="原批量提交待核验，当前只做已知导航"),
            "expected_effect": expected})

    def validate_recovery_candidate(self, observation, decision):
        if decision.observation == BATCH_ANIMATION:
            if not self._matches(_SKIP, observation):
                return False
            submission = self.submissions[self.category_in_flight]
            count = submission["count"]
            first = _animation_card(self.animation_reference, count)
            latest = _animation_card(observation, count)
            if (first and latest and latest < first) or not self._can_skip_clip(submission, latest):
                return False
            try:
                validate_target_continuity(self.animation_reference, observation, _SKIP.target, decision)
            except WorkflowViolation:
                return False
            return True
        self.recovery_navigator.validate_candidate(observation, decision)

    def reserve_recovery_input(self, decision, observation):
        if decision.observation == BATCH_ANIMATION:
            submission = self.submissions[self.category_in_flight]
            record = dict(frame=observation.frame.fingerprint, dispatch_status="requested")
            card = _animation_card(observation, submission["count"])
            if card:
                record["card_index"] = card
            submission.setdefault("animation_skips", []).append(record)
            self.animation_skip_released = False
            self.animation_baseline_card = None
            return
        self.recovery_navigator.observation = self.recovery_navigator.current_observation(observation)
        self.recovery_navigator.before_dispatch(decision, observation.frame.fingerprint)

    def recovery_dispatched(self, decision):
        if decision.observation == BATCH_ANIMATION:
            self.submissions[self.category_in_flight]["animation_skips"][-1]["dispatch_status"] = "runtime_returned"
            return
        self.recovery_navigator.action_executed(decision)

    def recovery_input_unknown(self, decision, fingerprint):
        if decision.observation == BATCH_ANIMATION:
            self.submissions[self.category_in_flight]["animation_skips"][-1]["dispatch_status"] = "unknown"
            return
        self.recovery_navigator.input_unknown(decision, fingerprint)
