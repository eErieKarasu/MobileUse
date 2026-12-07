"""Bounded navigation while a separate batch resource receipt remains pending.

This graph never owns or settles the resource authorization. It can only return
to the submitted category/result so the original workflow can verify its receipt.
"""
from copy import deepcopy

from .gacha_batch import BATCH_CONFIRM, BATCH_RESULT, CATEGORY_PAGE
from .gacha_perception import CONFIRM_FREE, HOME, HOME_PROMO, UNVERIFIED_CONFIRMATION
from .gacha_startup import (
    PANEL_DISMISS_TARGETS,
    STARTUP_ACTIVITY_BACKDROP, STARTUP_DOWNLOADING, STARTUP_OVERLAY, STARTUP_RECOVERY_ENTRIES,
    STARTUP_WAIT_LIMIT, STARTUP_WAIT_SCENES,
    UNKNOWN_RECHECK_DELAYS, StartupWorkflow, startup_effect, startup_nodes,
)
from perception.observation import ObservationError
from tasks.graph import Node, PendingTransition, WorkflowHandoff
from tasks.workflow import WorkflowViolation


class RecoveryNavigator(StartupWorkflow):
    """A navigation-only companion; the caller must retain its resource pending.

    Call step(observation), validate_candidate(observation, decision), then
    before_dispatch(decision, frame_fingerprint) and durably save snapshot()
    BEFORE sending any input. action_executed/input_unknown update transport
    facts and must also be saved. None from step hands control back to the
    original receipt verifier and never authorizes a result-page return tap.
    """
    id = "browndust2-pending-receipt-navigation-v1"

    def __init__(self, observer, category):
        if category not in {"costume", "equipment"}:
            raise ValueError("Receipt recovery requires the submitted category")
        self.category = category
        self.loading_waits = 0
        self.unknown_waits = 0
        self.journal = []
        self.dispatch_status = None
        self.dispatch_frame = None
        self.resumed = False
        route = (*STARTUP_RECOVERY_ENTRIES, "recovery_close_promo", "recovery_open_gacha",
                 "recovery_result_ready", "recovery_category_ready", "recovery_switch_category",
                 "recovery_paid_confirmation", "recovery_batch_confirmation", "recovery_single_confirmation")
        nodes = (
            *(node for node in startup_nodes(route) if node.id in STARTUP_RECOVERY_ENTRIES),
            Node("recovery_close_promo", HOME_PROMO, "back", "关闭已识别的通行证弹窗以核验已有抽卡",
                 overlays=("present",), next=route, max_waits=12, max_visits=2),
            Node("recovery_open_gacha", HOME, "tap", "返回抽抽乐以核验已有提交，不发起抽取",
                 target="open_gacha", next=route, max_waits=12, max_visits=2),
            Node("recovery_result_ready", BATCH_RESULT, "stop", "已到结果页，交回原提交回执核验"),
            Node("recovery_category_ready", CATEGORY_PAGE, "stop", "已到原提交分类，交回原提交回执核验",
                 when=lambda flow, obs: flow._category(obs) == flow.category),
            Node("recovery_switch_category", CATEGORY_PAGE, "tap", "切回原提交分类以核验已有抽卡",
                 target="batch_other_tab", next=route, max_waits=8, max_visits=2,
                 when=lambda flow, obs: flow._other_category(obs)),
            Node("recovery_paid_confirmation", UNVERIFIED_CONFIRMATION, "stop", "恢复导航遇到费用不明确认框，保留待核验提交",
                 overlays=("present",)),
            Node("recovery_batch_confirmation", BATCH_CONFIRM, "stop", "恢复导航遇到免费确认框，禁止重复提交",
                 overlays=("present",)),
            Node("recovery_single_confirmation", CONFIRM_FREE, "stop", "恢复导航不能确认新的单抽",
                 overlays=("present",)),
        )
        super().__init__(observer, nodes, route, id=self.id)

    @staticmethod
    def _category(observation):
        try:
            return observation.element("batch_category").attributes.get("category")
        except ObservationError:
            return None

    def _other_category(self, observation):
        try:
            tab = observation.element("batch_other_tab")
        except ObservationError:
            return False
        return self._category(observation) in {"costume", "equipment"} - {self.category} and (
            tab.attributes.get("category") == self.category)

    def effect(self, observation):
        effect = super().effect(observation)
        if not effect:
            return None
        effect = startup_effect(self.pending, observation, effect)
        if self.pending.node.id == "recovery_switch_category" and observation.classified_scene == CATEGORY_PAGE:
            return effect.model_copy(update={"status": "transition_verified" if self._category(observation) == self.category
                                             else "no_effect"})
        if observation.classified_scene in STARTUP_WAIT_SCENES or observation.classified_scene in {"unknown", self.pending.before}:
            effect = effect.model_copy(update={"status": "no_effect"})
        return effect

    def transition_observed(self, node):
        if self.journal:
            self.journal[-1]["receipt"] = dict(status="observed", frame=self.observation.frame.fingerprint,
                                               scene=self.observation.classified_scene)
        self.dispatch_status = self.dispatch_frame = None

    def step(self, observation):
        self.observation = self.current_observation(observation)
        page = self.observation.classified_scene
        if page in {STARTUP_OVERLAY, STARTUP_ACTIVITY_BACKDROP}:
            self.node = None
            self.last_effect = self.effect(self.observation)
            return self._control("stop", "抽卡回执待核验，保留当前弹窗与原提交记录")
        if page == "unknown":
            self.node = None
            self.last_effect = self.effect(self.observation)
            if self.unknown_waits >= len(UNKNOWN_RECHECK_DELAYS):
                return self._control("stop", "恢复导航五次复查后仍未识别当前画面，保留待核验抽卡")
            if self.pending and self.pending.waits < self.pending.node.max_waits:
                self.pending.waits += 1
            seconds = UNKNOWN_RECHECK_DELAYS[self.unknown_waits]
            self.unknown_waits += 1
            return self._control("wait", "重新观察恢复导航的未知画面，保留待核验抽卡", wait_seconds=seconds)
        self.unknown_waits = 0
        if not self.pending and page in STARTUP_WAIT_SCENES:
            self.node = self.last_effect = None
            phase = "数据下载" if page == STARTUP_DOWNLOADING else "加载"
            if self.loading_waits >= STARTUP_WAIT_LIMIT:
                return self._control("stop", "恢复导航" + phase + "等待达到上限，保留待核验抽卡")
            self.loading_waits += 1
            return self._control("wait", "等待恢复导航的" + phase + "完成")
        try:
            decision = super().propose_local(observation)
            if (decision.move.action == "stop" and self.pending and self.last_effect
                    and self.last_effect.status == "no_effect"
                    and self.pending.waits >= self.pending.node.max_waits
                    and self.visits.get(self.pending.node.id, 0) < 2
                    and self._matches(self.pending.node, self.observation)):
                if self.pending.node.target in PANEL_DISMISS_TARGETS:
                    return self._control("stop", "恢复导航未确认原弹窗已关闭，保留待核验抽卡")
                # The failed navigation has been positively reidentified; a
                # second navigation input cannot consume draw resources.
                if self.journal:
                    self.journal[-1]["receipt"] = dict(status="no_effect", frame=observation.frame.fingerprint,
                                                       scene=observation.classified_scene)
                self.pending = None
                self.dispatch_status = self.dispatch_frame = None
                self.candidates = self.entries
                decision = super().propose_local(observation)
        except WorkflowHandoff as exc:
            self.node = None
            return self._control("stop", "恢复导航没有已知无费用路径：" + str(exc))
        if (decision.move.action == "stop" and self.node is not None
                and self.node.id in {"recovery_result_ready", "recovery_category_ready"}
                and self.pending is None):
            return None
        return decision

    def before_dispatch(self, decision, fingerprint):
        if (self.node is None or self.node.action not in {"tap", "back"}
                or decision.move.action != self.node.action or self.pending is not None
                or self.observation is None or self.observation.frame.fingerprint != fingerprint):
            raise WorkflowViolation("恢复导航输入与当前观察不一致")
        self.validate_candidate(self.observation, decision)
        attempts = self.visits.get(self.node.id, 0)
        if attempts >= 2:
            raise WorkflowViolation("恢复导航重试达到上限")
        self.pending = PendingTransition(self.node, self.observation.classified_scene)
        self.visits[self.node.id] = attempts + 1
        self.dispatch_status, self.dispatch_frame = "requested", fingerprint
        self.journal.append(dict(node=self.node.id, attempt=attempts + 1, before=self.pending.before,
                                 frame=fingerprint, move=decision.move.model_dump(),
                                 dispatch_status="requested", receipt=None))

    def action_executed(self, decision):
        if self.pending is None:
            self.before_dispatch(decision, self.observation.frame.fingerprint)
        if self.dispatch_status != "requested":
            raise WorkflowViolation("恢复导航输入没有待发送记录")
        self.dispatch_status = "runtime_returned"
        self.journal[-1]["dispatch_status"] = self.dispatch_status

    def input_unknown(self, decision, fingerprint):
        if self.pending is None:
            self.before_dispatch(decision, fingerprint)
        self.dispatch_status = "unknown"
        self.journal[-1]["dispatch_status"] = self.dispatch_status
        # Unlike resource submission, an unknown navigation transport may be
        # retried only after bounded observation confirms the same safe target.

    def snapshot(self):
        return dict(version=1, workflow=self.id, category=self.category, loading_waits=self.loading_waits,
                    unknown_waits=self.unknown_waits,
                    visits=dict(self.visits), journal=deepcopy(self.journal),
                    pending=dict(node=self.pending.node.id, before=self.pending.before, waits=self.pending.waits,
                                 dispatch_status=self.dispatch_status, frame=self.dispatch_frame) if self.pending else None)

    def restore(self, snapshot):
        try:
            if not isinstance(snapshot, dict):
                raise ValueError("Invalid recovery snapshot")
            unknown_waits = snapshot.get("unknown_waits", 0)
            if (snapshot["version"] != 1 or snapshot["workflow"] != self.id
                    or snapshot["category"] != self.category or type(snapshot["loading_waits"]) is not int
                    or not 0 <= snapshot["loading_waits"] <= STARTUP_WAIT_LIMIT
                    or type(unknown_waits) is not int or not 0 <= unknown_waits <= len(UNKNOWN_RECHECK_DELAYS)):
                raise ValueError("Invalid recovery identity")
            visits, journal, pending = snapshot["visits"], deepcopy(snapshot["journal"]), snapshot["pending"]
            if not isinstance(visits, dict) or not isinstance(journal, list):
                raise ValueError("Invalid recovery history")
            if any(key not in self.nodes or self.nodes[key].action not in {"tap", "back"}
                   or type(value) is not int or not 1 <= value <= 2 for key, value in visits.items()):
                raise ValueError("Invalid navigation attempts")
            counts = {}
            for record in journal:
                node = self.nodes[record["node"]]
                count = counts.get(node.id, 0) + 1
                if (node.action not in {"tap", "back"} or record["attempt"] != count or count > 2
                        or record["dispatch_status"] not in {"requested", "unknown", "runtime_returned"}
                        or record["move"]["action"] != node.action or not isinstance(record["frame"], str)
                        or not record["frame"] or not isinstance(record["before"], str)):
                    raise ValueError("Invalid navigation record")
                counts[node.id] = count
            if counts != visits:
                raise ValueError("Navigation attempt journal mismatch")
            transition = None
            if pending is not None:
                node = self.nodes[pending["node"]]
                if (node.action not in {"tap", "back"} or not journal or journal[-1]["node"] != node.id
                        or pending["dispatch_status"] != journal[-1]["dispatch_status"]
                        or pending["frame"] != journal[-1]["frame"] or pending["before"] != journal[-1]["before"]
                        or type(pending["waits"]) is not int or not 0 <= pending["waits"] <= node.max_waits
                        or journal[-1].get("receipt") is not None):
                    raise ValueError("Invalid pending navigation")
                transition = PendingTransition(node, pending["before"], pending["waits"])
            elif journal and journal[-1].get("receipt") is None:
                raise ValueError("Unsettled navigation missing pending record")
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise WorkflowViolation("恢复导航持久记录不一致，保留原始待核验抽卡") from exc
        self.loading_waits = snapshot["loading_waits"]
        self.unknown_waits = unknown_waits
        self.visits, self.journal, self.pending = dict(visits), journal, transition
        self.dispatch_status = pending["dispatch_status"] if pending else None
        self.dispatch_frame = pending["frame"] if pending else None
        self.node = self.observation = self.last_effect = None
        self.candidates = self.entries
        self.resumed = True
        return self

    def context(self):
        return {**super().context(), "category": self.category, "navigation_only": True,
                "loading_waits": self.loading_waits, "dispatch_status": self.dispatch_status,
                "resumed": self.resumed, "navigation_journal": deepcopy(self.journal)}
