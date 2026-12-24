"""BrownDust2's fixed free-draw route across positively identified pools."""
from pathlib import Path

from .autonomy import ActionCost, AutonomousRequest
from .gacha_perception import (
    CONFIRM_FREE, HOME, HOME_PROMO, POOL, RESULT, UNVERIFIED_CONFIRMATION, GachaObserver,
)
from perception.rapid_text import RapidOcrTextBackend
from tasks.graph import GraphWorkflow, Node, ResourceStage, SwipeInTarget, WorkflowHandoff
from tasks.workflow import WorkflowViolation


class FreeDrawWorkflow(GraphWorkflow):
    id = "browndust2-free-draw-v1"

    def __init__(self, observer, goals, batch_goals=()):
        self.goals = frozenset(goals)
        self.batch_goals = frozenset(batch_goals)
        self.scope_id = None
        self.finished_scopes = set()
        self.seen_categories = set()
        self.observed_pools = {}
        self.observed_slots = set()
        self.scope_positions = {}
        self.ambiguous_scopes = set()
        self.expected_selection = None
        self.scroll_offsets = {}
        self.scrolled_categories = set()
        self.scroll_from = None
        resume = ("prepare_single", "select_pool", "scroll_pool", "switch_category",
                  "orphaned_confirmation", "unsafe_confirmation")
        pool_route = (*resume, "coverage_unknown")
        nodes = (
            Node("recover_home", HOME_PROMO, "call", "从已识别的通行证弹窗返回主页",
                 overlays=("present",), subflow=("close_pass",), next=("open_gacha",)),
            Node("close_pass", HOME_PROMO, "back", "返回并关闭当前通行证弹窗",
                 overlays=("present",), next=("home_returned",), recover=True, max_visits=1),
            Node("home_returned", HOME, "return", "已重新识别主页"),
            Node("open_gacha", HOME, "tap", "从主页打开抽抽乐", target="open_gacha",
                 next=pool_route, recover=True, max_visits=2, target_jitter=8),
            Node("prepare_single", POOL, "tap", "打开当前卡池的免费单抽确认框",
                 target="single_draw", next=("commit_single",), target_jitter=12, max_visits=10,
                 when=lambda workflow, observation: workflow._can_prepare_single(observation),
                 resource=ResourceStage(phase="prepare", key="free_single"),
                 expected="出现确认抽抽乐弹窗，正文和费用栏同时确认免费1次"),
            Node("commit_single", CONFIRM_FREE, "tap", "确认本轮已打开的零成本单抽",
                 target="confirm_free", next=("return_result", "pool_finished"), overlays=("present",),
                 target_jitter=8, max_waits=4, max_visits=10,
                 resource=ResourceStage(phase="commit", key="free_single"),
                 expected="出现本次抽取结果，抽抽乐点数增加1点，单抽按钮改为抽卡券价格"),
            Node("orphaned_confirmation", CONFIRM_FREE, "stop", "确认框没有本轮打开记录，停止输入",
                 overlays=("present",)),
            Node("unsafe_confirmation", UNVERIFIED_CONFIRMATION, "stop", "无法确认此弹窗的费用或次数",
                 overlays=("present",)),
            Node("select_pool", None, "tap", "检查当前卡池栏中另一张可定位的卡片", target="next_pool",
                 next=pool_route, recover=True, max_visits=12),
            Node("scroll_pool", None, "swipe", "滑动已定位的卡池栏，检查右侧截断卡片",
                 target="pool_strip", swipe=SwipeInTarget((.80, .5), (.57, .5)),
                 when=lambda workflow, observation: workflow._can_scroll(observation),
                 next=pool_route, recover=True, max_visits=2),
            Node("switch_category", None, "tap", "切换至尚未检查的抽卡分类", target="next_category",
                 next=pool_route, recover=True, max_visits=2, target_jitter=8),
            Node("return_result", RESULT, "tap", "通过结果页返回箭头回到卡池栏", target="result_back",
                 next=pool_route, recover=True, max_visits=10),
            Node("coverage_unknown", None, "stop", "已检查可定位卡片，全部免费机会的覆盖仍未核验",
                 when=lambda workflow, observation: workflow._pool_identity(observation) is not None),
            Node("pool_finished", RESULT, "handoff", "已观察单池结果，继续检查每日目标的其他机会",
                 next=resume),
        )
        super().__init__(observer, nodes, ("recover_home", "open_gacha", "return_result", *pool_route), id=self.id)

    @staticmethod
    def _pool_identity(observation):
        if observation.classified_scene != POOL:
            return None
        return next((element for element in observation.elements if element.key == "pool_identity"), None)

    def _same_draw_target(self, reference, current):
        if (reference is None or self._pool_identity(reference) is None or self._pool_identity(current) is None or
                reference.observer_id != current.observer_id or current.overlay_state != "not_observed" or
                reference.overlay_state != current.overlay_state or
                (reference.frame.width, reference.frame.height) != (current.frame.width, current.frame.height)):
            return False
        before, after = reference.element("single_draw"), current.element("single_draw")
        return (before.input_mismatch(after, (before.bounds.center,)) is None and
                after.enabled is True and after.occluded is False)

    def should_reobserve(self, reference, current):
        return (self._same_draw_target(reference, current) and self._price_status(current) == "unknown" and
                self._new_opportunity(current))

    def validate_candidate(self, observation, decision):
        if self.node is not None and self.node.id == "prepare_single":
            if not self._same_draw_target(self.observation, observation):
                raise WorkflowViolation("Single draw pool, target or overlay changed before input")
            status = self._price_status(observation)
            if status != "free":
                raise WorkflowViolation(f"Single draw price is {status} on the same pool")
        super().validate_candidate(observation, decision)

    def _price_status(self, observation):
        return self._pool_identity(observation).attributes["price_status"]

    def _can_prepare_single(self, observation):
        return self._price_status(observation) == "free" and self._new_opportunity(observation)

    def _note_pool(self, observation):
        pool = self._pool_identity(observation)
        if pool is None:
            return
        attrs = pool.attributes
        category, slot, scope = attrs["category"], attrs["slot"], attrs["scope_id"]
        self.seen_categories.add(category)
        self.observed_pools[scope] = {**attrs, "frame": observation.frame.fingerprint}
        if slot:
            position = self._position(category, slot)
            self.observed_slots.add(position)
            first = self.scope_positions.setdefault(scope, position)
            if first != position:
                self.ambiguous_scopes.add(scope)

    def project(self, observation):
        pool = self._pool_identity(observation)
        if pool is None:
            return observation
        attrs = pool.attributes
        category = attrs["category"]
        aliases = {}
        keys = {e.key for e in observation.elements}
        if attrs["slot"] and "next_pool" not in keys:
            cards = [item for item in observation.elements if item.key.startswith("pool_card_")
                     and item.attributes["selected"] == "False"
                     and self._position(category, item.attributes["slot"]) not in self.observed_slots]
            if cards:
                first = min(cards, key=lambda item: (item.attributes["marked"] != "True", item.attributes["slot"]))
                aliases[first.key] = "next_pool"
        other = "equipment" if category == "costume" else "costume"
        if other not in self.seen_categories and "next_category" not in keys:
            tab = next((item for item in observation.elements if item.key == f"tab_{other}"), None)
            if tab is not None:
                aliases[tab.key] = "next_category"
        if not aliases:
            return observation
        # Give the observed control its workflow key once. A second copy at
        # the same coordinates would make an otherwise unique tap ambiguous.
        return observation.model_copy(update={
            "elements": [e.model_copy(update={"key": aliases[e.key]}) if e.key in aliases else e
                         for e in observation.elements],
            "uncertainty_items": [u.model_copy(update={"element_key": aliases[u.element_key]})
                                  if u.element_key in aliases else u for u in observation.uncertainty_items],
        })

    def propose_local(self, observation):
        effect = self.effect(observation)
        pending = self.pending
        selecting = self._selecting_pool()
        scrolling = pending is not None and pending.node.id == "scroll_pool"
        if scrolling and effect.status == "transition_verified":
            category, old_slot, _ = self.scroll_from
            new_slot = int(self._pool_identity(observation).attributes["slot"])
            self.scroll_offsets[category] = self.scroll_offsets.get(category, 0) + old_slot - new_slot
        if not (selecting or scrolling) or effect.status == "transition_verified":
            self._note_pool(observation)
        elif selecting and pending.waits >= pending.node.max_waits and self._selection_is_stale(observation):
            # A card can have the same OCR title as another card. Without a
            # distinct loaded title, neither the old nor the new slot proves
            # the identity of this newly selected opportunity.
            self.ambiguous_scopes.add(self.expected_selection[2])
        try:
            return super().propose_local(observation)
        except WorkflowHandoff as exc:
            # No local observer currently proves exhaustion of the whole list.
            # A recovery model may navigate back into the graph.
            if self._pool_identity(observation) is not None:
                return self._control("stop", "卡池仍可见，但本地转移或完整覆盖未核验")
            raise WorkflowHandoff(str(exc), navigation_only=True) from exc

    def effect(self, observation):
        effect = super().effect(observation)
        if effect and self.pending.node.id == "scroll_pool":
            pool = self._pool_identity(observation)
            if pool is not None:
                category, old_slot, scope = self.scroll_from
                attrs = pool.attributes
                if (attrs["category"] != category or attrs["scope_id"] != scope or not attrs["slot"] or
                        int(attrs["slot"]) >= old_slot):
                    return effect.model_copy(update={"status": "no_effect"})
        if effect and self._selecting_pool():
            pool = self._pool_identity(observation)
            if pool is None:
                return effect
            category, slot, prior_scope = self.expected_selection
            attrs = pool.attributes
            if (attrs["category"] != category or (slot and attrs["slot"] != slot) or
                    attrs["scope_id"] == prior_scope):
                return effect.model_copy(update={"status": "no_effect"})
        return effect

    def _selecting_pool(self):
        return self.pending is not None and self.pending.node.id in {"select_pool", "switch_category"}

    def _position(self, category, slot):
        return category, self.scroll_offsets.get(category, 0) + int(slot)

    def _can_scroll(self, observation):
        pool = self._pool_identity(observation)
        if pool is None:
            return False
        attrs = pool.attributes
        return (attrs["category"] not in self.scrolled_categories and bool(attrs["slot"]) and int(attrs["slot"]) > 1)

    def _selection_is_stale(self, observation):
        pool = self._pool_identity(observation)
        if pool is None:
            return False
        category, slot, prior_scope = self.expected_selection
        attrs = pool.attributes
        return attrs["category"] == category and attrs["slot"] == slot and attrs["scope_id"] == prior_scope

    def validate_request(self, request) -> None:
        super().validate_request(request)
        if (not isinstance(request, AutonomousRequest) or not request.allow_free_gacha or
                request.goal.strip() not in self.goals):
            raise ValueError("BrownDust2 free-draw workflow needs a configured goal alias and explicit free-draw permission")

    def for_request(self, request):
        if isinstance(request, AutonomousRequest) and request.goal.strip() in self.batch_goals:
            from .gacha_batch import BatchFreeDrawWorkflow, BatchGachaObserver
            return BatchFreeDrawWorkflow(BatchGachaObserver(self.observer.text_backend, mail_return=True), self.batch_goals)
        return self

    def _scope(self, observation):
        if self.node.id == "prepare_single":
            return self._visible_scope(observation)
        return self.scope_id

    @staticmethod
    def _visible_scope(observation):
        return observation.element("single_draw").attributes["scope_id"]

    def _new_opportunity(self, observation):
        scope = self._visible_scope(observation)
        if scope in self.finished_scopes or scope in self.ambiguous_scopes:
            return False
        pool = self._pool_identity(observation)
        if pool is not None and pool.attributes["slot"]:
            position = self._position(pool.attributes["category"], pool.attributes["slot"])
            return all(self.scope_positions.get(finished) != position for finished in self.finished_scopes)
        return True

    def resource_stage(self, decision, observation):
        if self.node and self.node.resource and decision.move.action == "tap":
            scope = self._scope(observation)
            if not scope:
                raise ValueError("Free confirmation has no prepared pool scope")
            return ResourceStage(phase=self.node.resource.phase, key=scope)
        return None

    def goal_fields(self, decision, observation):
        stage = self.resource_stage(decision, observation)
        if stage:
            cost = ActionCost(premium_currency=0, tickets=0, money_minor=0, draw_count=1, free_remaining=1,
                scope_id=stage.key, visible_evidence=("抽1次，费用栏显示免费1次" if stage.phase == "prepare"
                                                     else "确认抽抽乐，可免费进行1次，费用栏显示免费1次"))
            return {"operation": "free_gacha", "cost": cost.model_dump()}
        operation = {"wait": "observe", "stop": "none", "finish": "none"}.get(decision.move.action, "navigation")
        cost = ActionCost(premium_currency=None, tickets=None, money_minor=None, draw_count=0, free_remaining=None,
                          scope_id=None, visible_evidence="")
        return {"operation": operation, "cost": cost.model_dump()}

    def action_dispatched(self, node):
        if node.id == "prepare_single":
            self.scope_id = self._visible_scope(self.observation)
        elif node.id == "select_pool":
            attrs = self._pool_identity(self.observation).attributes
            self.expected_selection = (attrs["category"], self.observation.element("next_pool").attributes["slot"],
                                       attrs["scope_id"])
        elif node.id == "switch_category":
            self.expected_selection = self.observation.element("next_category").attributes["category"], None, None
        elif node.id == "scroll_pool":
            attrs = self._pool_identity(self.observation).attributes
            self.scroll_from = attrs["category"], int(attrs["slot"]), attrs["scope_id"]
            self.scrolled_categories.add(attrs["category"])

    def transition_observed(self, node):
        if node.id == "commit_single" and self.scope_id is not None:
            self.finished_scopes.add(self.scope_id)
            self.scope_id = None

    def context(self) -> dict:
        return {**super().context(), "prepared_pool_scope": self.scope_id,
                "completed_pool_scopes": sorted(self.finished_scopes),
                "visited_pool_categories": sorted(self.seen_categories),
                "inspected_pools": list(self.observed_pools.values()),
                "ambiguous_pool_scopes": sorted(self.ambiguous_scopes),
                "card_strip_offsets": dict(self.scroll_offsets),
                "coverage_complete": False}


def build_free_draw_workflow(observer, parameters: dict) -> FreeDrawWorkflow:
    goals = parameters.get("goals")
    batch_goals = parameters.get("batch_goals", [])
    if (set(parameters) - {"goals", "batch_goals"} or not isinstance(goals, list) or not goals or
            not isinstance(batch_goals, list)):
        raise ValueError("The BrownDust2 free-draw workflow requires distinct configured goal aliases")
    aliases = [*goals, *batch_goals]
    if (any(not isinstance(goal, str) or not goal.strip() or goal != goal.strip() for goal in aliases) or
            len(set(aliases)) != len(aliases)):
        raise ValueError("The BrownDust2 free-draw workflow requires distinct configured goal aliases")
    return FreeDrawWorkflow(observer, goals, batch_goals)


def build_gacha_observer(binding, _project_root: Path) -> GachaObserver:
    if binding.resource is not None or binding.parameters:
        raise ValueError("The BrownDust2 gacha observer uses the bundled RapidOCR models")
    return GachaObserver(RapidOcrTextBackend())
