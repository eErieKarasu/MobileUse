"""Durable BrownDust2 batch facts; observations never grant input authority."""
from copy import deepcopy
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from core.contracts import TaskContract
from runtime.session import GoalSession
from tasks.graph import PendingTransition
from tasks.workflow import WorkflowViolation


def batch_state_path(logs_root, identity):
    digest = hashlib.sha256(identity.encode()).hexdigest()[:16]
    return logs_root / ".state" / "browndust2" / (digest + "-free-batch.json")


class BatchState:
    def init_state(self):
        self.balance_before = None
        self.balance_after = None
        self.submissions = {}
        self.recovering_submission = False
        self.animation_skip_released = False
        self.animation_baseline_card = None
        self.animation_reference = None
        self.recovery_navigator = None
        self.recovery_snapshot = None
        self.resumed = False
        self.store = None
        self.state_path = None
        self.logs_root = None
        self.legacy_audit = None
        self.session = None
        self.run_name = None
        self.fresh_attempt_archive = None
        self.fresh_attempt_sources = None
        self.fresh_attempt_ancestors = []
        self.require_fresh_runtime = False
        self.state_day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()

    def configure_storage(self, logs_root, identity):
        self.state_path = batch_state_path(logs_root, identity)
        self.logs_root = logs_root

    def bind_runtime(self, log, session):
        from runtime.checkpoint import DurableState
        if self.state_path is None or session is None:
            raise WorkflowViolation("批量免费抽卡缺少持久化路径或授权账本")
        self.store = DurableState(self.state_path)
        self.run_name, self.session = str(log.path.resolve()), session
        try:
            state = self.store.load()
            if self.logs_root is not None:
                from .gacha_legacy import ensure_legacy_batches_settled
                self.legacy_audit = ensure_legacy_batches_settled(self.logs_root, self.observer)
                log.event("legacy_batch_audit", **self.legacy_audit)
            if state is None:
                return
            self._restore_state(log, session, state)
            if self.require_fresh_runtime and self.resumed:
                raise WorkflowViolation("连续验收要求独立完整尝试，当前状态必须恢复，停止于启动前并保留原状态")
        except BaseException:
            self.close_runtime()
            raise

    def validated_ledger(self, rules, state):
        """Validate historical facts before even considering a calendar rollover."""
        try:
            version = state.get("version")
            if (type(version) is not int or version not in {1, 2}
                    or state.get("workflow") != self.id or type(state["completed"]) is not bool):
                raise ValueError("Invalid workflow state")
            date.fromisoformat(state["day"])
            snapshot = state["session"]
            old = GoalSession(TaskContract.model_validate(snapshot["contract"]), rules)
            old.restore(snapshot)
            submissions = state["submissions"]
            if not isinstance(submissions, dict) or not submissions.keys() <= {"costume", "equipment"}:
                raise ValueError("Invalid batch categories")
            balance_keys = {"paid", "free", "tickets"} if version == 1 else {"paid"}
            for field in ("balance_before", "balance_after"):
                balance = state[field]
                if balance is not None and (not isinstance(balance, dict) or
                        set(balance) != balance_keys or
                        any(not isinstance(value, str) or not value.isascii() or not value.isdigit()
                            for value in balance.values())):
                    raise ValueError("Invalid balance")
            journal = {record["id"]: record for record in old.journal if record["operation"] == "free_gacha"}
            if submissions and state["balance_before"] is None:
                raise ValueError("A resource submission requires a complete pre-draw balance")
            if len(journal) != len(submissions):
                raise ValueError("Submission journal is incomplete")
            action_ids = set()
            for category, submission in submissions.items():
                record = journal[submission["action_id"]]
                if (submission["action_id"] in action_ids or type(submission["count"]) is not int or
                        not 1 <= submission["count"] <= 10 or record["claim"]["units"] != submission["count"] or
                        record["claim"]["capability"] != "free_gacha" or
                        submission["balance_before"] != state["balance_before"] or
                        submission["dispatch_status"] != record["dispatch_status"]):
                    raise ValueError("Submission does not match journal")
                action_ids.add(submission["action_id"])
                skips = submission.get("animation_skips", [])
                if (not isinstance(skips, list) or len(skips) > submission["count"]
                        or skips and submission["dispatch_status"] != "runtime_returned"):
                    raise ValueError("Invalid animation navigation for this submission")
                last_card = 0
                for index, skip in enumerate(skips):
                    if (not isinstance(skip, dict) or not isinstance(skip.get("frame"), str) or not skip["frame"]
                            or skip.get("dispatch_status") not in {"requested", "runtime_returned", "unknown"}
                            or index < len(skips) - 1 and skip["dispatch_status"] != "runtime_returned"):
                        raise ValueError("Invalid animation navigation history")
                    if "card_index" in skip:
                        card = skip["card_index"]
                        if type(card) is not int or not last_card < card <= submission["count"]:
                            raise ValueError("Invalid animation card order")
                        last_card = card
                receipt = submission.get("receipt")
                if record["outcome"] == "observed":
                    if receipt != record["effect_observations"][-1]:
                        raise ValueError("Submission receipt does not match journal")
                elif receipt is not None:
                    raise ValueError("Unsettled submission has a receipt")
            pending = state.get("pending_node")
            if pending is not None and pending not in self.nodes:
                raise ValueError("Unknown pending graph node")
            if old.pending and not pending:
                raise ValueError("Pending input is missing its graph node")
            if old.pending and old.pending["claim"]["requires_receipt"]:
                category = state["category_in_flight"]
                submission = submissions[category]
                if (pending != "commit_batch" or submission["action_id"] != old.pending["id"] or
                        str(submission["count"]) != str(state["submitted_count"])):
                    raise ValueError("Pending resource input has no matching category")
            visits = state["visits"]
            if not isinstance(visits, dict) or any(key not in self.nodes or type(value) is not int or value < 0
                                                   for key, value in visits.items()):
                raise ValueError("Invalid graph visits")
            if state["completed"] and (old.pending or old.transaction or not old.completion_outcome or
                    any(not submission.get("receipt") for submission in submissions.values()) or
                    state["balance_before"] is None or state["balance_before"] != state["balance_after"]):
                raise ValueError("Completed state contains unfinished or unbalanced inputs")
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise WorkflowViolation("批量抽卡持久状态与授权账本或回执不一致，保留原文件") from exc
        return old

    def _restore_state(self, log, session, state):
        self.validated_ledger(session.rules, state)
        prior_day, today = date.fromisoformat(state["day"]), date.fromisoformat(self.state_day)
        if prior_day > today:
            raise WorkflowViolation("批量抽卡持久状态日期晚于当前日期，停止于启动前并保留原状态")
        # Cross-day recovery keeps the original ledger. Only an explicit fresh
        # run may archive an older failed attempt proven free of resource input.
        if (prior_day == today or self.require_fresh_runtime) and self._archive_empty_failed_attempt(log, state):
            return
        # A calendar change never clears an unresolved submission. A completed
        # prior day is archived before the new day's independent observations.
        if prior_day < today and state.get("completed"):
            archive = self.state_path.with_name(self.state_path.stem + "-" + state["day"] + ".json")
            from runtime.checkpoint import DurableState
            with DurableState(archive) as old:
                archived = old.load()
                if archived is None:
                    old.save(state)
                elif archived != state:
                    raise WorkflowViolation("历史批量抽卡归档已存在且内容不同，保留两份状态")
            return
        session.restore(state["session"])
        self.resumed = True
        self.state_day = state["day"]
        # Validate the original snapshot and its submissions together before
        # projecting the game facts. The runtime restores its ledger verbatim.
        self.balance_before = {"paid": state["balance_before"]["paid"]} if state["balance_before"] else None
        self.balance_after = {"paid": state["balance_after"]["paid"]} if state["balance_after"] else None
        self.submissions = {category: {**submission, "balance_before": dict(self.balance_before)}
                            for category, submission in state["submissions"].items()}
        self.category_in_flight = state.get("category_in_flight")
        self.submitted_count = state.get("submitted_count")
        self.switching_to = state.get("switching_to")
        self.recovery_snapshot = state.get("recovery_navigation")
        self.opened = set(self.submissions)
        # Old terminal frames cannot prove today's visible page is unobscured.
        self.cleared, self.previous_empty = {}, None
        self.visits = state.get("visits", {})
        pending = state.get("pending_node")
        if session.pending is None and pending != "commit_batch":
            # Navigation can be settled by the runtime before GraphWorkflow
            # consumes its receipt. Start from fresh entries in that case.
            pending = None
        if session.pending and session.pending["claim"]["requires_receipt"]:
            pending = "commit_batch"
            self.recovering_submission = True
            record = self.submissions.get(self.category_in_flight)
            if not record or int(self.submitted_count) != record["count"] or record["action_id"] != session.pending["id"]:
                raise WorkflowViolation("待核验批量提交与持久分类/次数不匹配")
        if pending:
            if pending not in self.nodes:
                raise WorkflowViolation("持久状态含未知流程节点")
            self.pending = PendingTransition(self.nodes[pending], state.get("pending_before") or "unknown")
        log.event("batch_state_restored", path=str(self.state_path), previous_run=state.get("run"),
                  pending_submission=self.recovering_submission)

    def _archive_empty_failed_attempt(self, log, state):
        """Start independently after a failed attempt with no resource input.

        Every existing input must be workflow navigation with an empty resource
        claim. A pending ordinary input can be cancelled by the explicit cold
        restart without claiming it took effect. Resources always use recovery.
        Archive the complete validated state before a later checkpoint can
        replace the current pointer; original run logs remain untouched.
        """
        ledger = state["session"]["state"]
        if (state["completed"] or state["submissions"]
                or state.get("recovery_navigation") is not None
                or any(ledger[name] for name in ("transaction", "attempted", "observed", "spent"))):
            return False
        pending = self.nodes.get(state.get("pending_node"))
        if pending and (pending.resource is not None or pending.action not in {"tap", "swipe", "back"}):
            return False
        nav_pending = ledger["pending"]
        if nav_pending and (not ledger["journal"] or
                any(nav_pending.get(key) != ledger["journal"][-1].get(key) for key in
                    ("id", "origin", "operation", "claim", "move", "frame_fingerprint", "dispatch_status"))):
            return False
        for record in ledger["journal"]:
            claim = record["claim"]
            node = self.nodes.get(record["subgoal"]["id"])
            receipt = record.get("effect_observations", [])
            if (record.get("origin") != "workflow" or record["operation"] != "navigation"
                    or claim["capability"] is not None or claim["units"] != 0
                    or claim["requires_receipt"] or claim["resources"] != []
                    or node is None or node.resource is not None or node.action not in {"tap", "swipe", "back"}
                    or record["move"]["action"] not in {"tap", "swipe", "back"}):
                return False
            if nav_pending and record["id"] == nav_pending["id"]:
                if (record["dispatch_status"] not in {"requested", "runtime_returned", "unknown"}
                        or record["outcome"] not in {"dispatch_requested", "runtime_returned", "unknown", "no_effect", "unexpected"}):
                    return False
            elif (record["dispatch_status"] != "runtime_returned"
                    or record["outcome"] not in {"observed", "no_effect", "unexpected"} or not receipt
                    or receipt[-1]["assessment"]["action_id"] != record["id"]
                    or receipt[-1]["assessment"]["outcome"] != record["outcome"]):
                return False
        try:
            result_path = (Path(state["run"]) / "result.json").resolve()
            root = Path(self.logs_root) if self.logs_root is not None else self.state_path.parent
            if not result_path.is_relative_to(root.resolve()) or not result_path.is_file():
                return False
            result_bytes = result_path.read_bytes()
            result = json.loads(result_bytes)
            if result.get("status") not in {"stopped", "interrupted", "error"}:
                return False
            # Do not trust a terminal label that contradicts its input ledger.
            prior = result.get("autonomy", {})
            aliases = dict(revisions="plan_revisions", verified="verified_subgoals",
                           pending="pending_action", transaction="resource_transaction")
            if (any(prior.get(aliases.get(name, name)) != value for name, value in ledger.items())
                    or prior.get("authorization", prior.get("contract")) != state["session"]["contract"]
                    or prior.get("authorization_sha256", prior.get("contract_sha256")) !=
                    state["session"]["contract_sha256"]):
                return False
            actions_path = result_path.with_name("actions.jsonl").resolve()
            if not actions_path.is_relative_to(root.resolve()) or not actions_path.is_file():
                return False
            actions_bytes = actions_path.read_bytes()
            ancestors = self._verify_navigation_sources(root, result_path, result, ledger["journal"])
        except (KeyError, OSError, TypeError, ValueError):
            return False
        encoded = json.dumps(state, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
        digest = hashlib.sha256(encoded).hexdigest()[:20]
        archive = self.state_path.with_name(self.state_path.stem + "-attempt-" + digest + ".json")
        from runtime.checkpoint import DurableState
        with DurableState(archive) as old:
            archived = old.load()
            if archived is None:
                old.save(state)
            elif archived != state:
                raise WorkflowViolation("无资源失败尝试的归档已存在且内容不一致，保留原状态")
        sources = dict(state=dict(path=str(self.state_path), sha256=hashlib.sha256(self.state_path.read_bytes()).hexdigest()),
                       result=dict(path=str(result_path), sha256=hashlib.sha256(result_bytes).hexdigest()),
                       actions=dict(path=str(actions_path), sha256=hashlib.sha256(actions_bytes).hexdigest()))
        reason = ("显式取消非资源待核验导航并保留原transport事实，独立重新冷启动" if nav_pending else
                  "仅已结算普通导航且无资源尝试，独立重新冷启动")
        provenance = dict(version=1, reason=reason, archive=str(archive), sources=sources,
                          navigation_inputs=len(ledger["journal"]), navigation_ancestors=ancestors,
                          cancelled_navigation_pending=deepcopy(nav_pending))
        with DurableState(archive.with_suffix(".provenance.json")) as evidence:
            existing = evidence.load()
            if existing is None:
                evidence.save(provenance)
            elif existing != provenance:
                raise WorkflowViolation("无资源失败尝试的来源证明不一致，保留原状态")
        self.fresh_attempt_archive = str(archive)
        self.fresh_attempt_sources = sources
        self.fresh_attempt_ancestors = ancestors
        log.event("resource_free_failed_attempt_archived", path=str(archive), previous_run=state["run"],
                  sources=sources, navigation_inputs=len(ledger["journal"]), navigation_ancestors=ancestors,
                  cancelled_navigation_pending=deepcopy(nav_pending), reason=provenance["reason"])
        return True

    @staticmethod
    def _verify_navigation_sources(root, result_path, result, journal):
        """Bind inherited navigation records to original run logs, without replay.

        executed_actions is per run while a restored ledger includes ancestors.
        Follow only hash-recorded result/actions under the same logs root, and
        require each ancestor journal to be an unchanged exact prefix.
        """
        ancestors, visited = [], set()
        current_path, current_result, current_journal = result_path, result, journal
        for depth in range(32):
            if current_path in visited or not current_path.is_relative_to(root.resolve()):
                raise ValueError("Navigation history is cyclic or outside the logs root")
            visited.add(current_path)
            action_path = current_path.with_name("actions.jsonl").resolve()
            if not action_path.is_relative_to(root.resolve()):
                raise ValueError("Navigation transport is outside the logs root")
            action_bytes = action_path.read_bytes()
            events = [json.loads(line) for line in action_bytes.splitlines()]
            requests = [event for event in events if event.get("event") == "action_requested"]
            prefix = len(current_journal) - len(requests)
            if prefix < 0:
                raise ValueError("Navigation requests exceed the original ledger")
            local = current_journal[prefix:]
            if current_result.get("executed_actions") != sum(record["dispatch_status"] == "runtime_returned" for record in local):
                raise ValueError("Original run action count contradicts transport facts")
            for event, record in zip(requests, local):
                if (any(event.get("autonomous_action", {}).get(key) != record[key] for key in
                        ("id", "origin", "operation", "claim", "move", "frame_fingerprint"))
                        or event.get("workflow_node") != record["subgoal"]["id"]
                        or event.get("action") != record["move"]
                        or event.get("frame_fingerprint") != record["frame_fingerprint"]):
                    raise ValueError("Original navigation request contradicts the ledger")
            if depth:
                ancestors.append(dict(result=dict(path=str(current_path), sha256=hashlib.sha256(current_path.read_bytes()).hexdigest()),
                                      actions=dict(path=str(action_path), sha256=hashlib.sha256(action_bytes).hexdigest())))
            if prefix == 0:
                return ancestors
            restored = [event for event in events if event.get("event") == "batch_state_restored"]
            if len(restored) != 1:
                raise ValueError("Inherited navigation has no unique original run")
            current_path = (Path(restored[0]["previous_run"]) / "result.json").resolve()
            if not current_path.is_relative_to(root.resolve()):
                raise ValueError("Inherited navigation is outside the logs root")
            current_result = json.loads(current_path.read_bytes())
            current_journal = current_journal[:prefix]
            if current_result.get("autonomy", {}).get("journal") != current_journal:
                raise ValueError("Inherited navigation differs from its original result")
        raise ValueError("Navigation history exceeds its finite audit bound")

    def checkpoint(self, session):
        if self.store is None:
            return
        # Keep the original requested/unknown transport facts. A receipt records
        # a separate observation; it does not rewrite that historical input.
        for record in session.journal:
            if record.get("operation") != "free_gacha":
                continue
            for submission in self.submissions.values():
                if submission.get("action_id") == record["id"]:
                    submission["dispatch_status"] = record["dispatch_status"]
                    if record["outcome"] == "observed":
                        submission["receipt"] = deepcopy(record["effect_observations"][-1])
        if session.pending and session.pending["operation"] == "free_gacha":
            submission = self.submissions.get(self.category_in_flight)
            if submission is None:
                raise WorkflowViolation("资源输入缺少持久分类提交记录")
            if submission.get("action_id") not in {None, session.pending["id"]}:
                raise WorkflowViolation("分类提交已绑定另一资源输入，禁止覆盖")
            submission["action_id"] = session.pending["id"]
            submission["dispatch_status"] = session.pending["dispatch_status"]
        pending = self.pending.node if self.pending else self.node if session.pending else None
        payload = dict(version=2, workflow=self.id, day=self.state_day, run=self.run_name,
            session=session.snapshot(), balance_before=self.balance_before, balance_after=self.balance_after,
            submissions=self.submissions, category_in_flight=self.category_in_flight,
            submitted_count=self.submitted_count, switching_to=self.switching_to,
            pending_node=pending.id if pending else None,
            pending_before=self.pending.before if self.pending else self.observation.classified_scene if self.observation else None,
            visits=self.visits, completed=(self.completion_outcome is not None or session.completion_outcome is not None)
                and session.pending is None and session.transaction is None
                and all(item.get("receipt") for item in self.submissions.values()),
            cleared_categories=self.cleared,
            recovery_navigation=self.recovery_navigator.snapshot() if self.recovery_navigator else self.recovery_snapshot)
        self.validated_ledger(session.rules, payload)
        self.store.save(payload)

    def close_runtime(self):
        if self.store is not None:
            self.store.close()
            self.store = None

    def state_context(self):
        return dict(balance_before=self.balance_before, balance_after=self.balance_after,
                    submissions=deepcopy(self.submissions), resumed=self.resumed,
                    persistent_state=str(self.state_path) if self.state_path else None,
                    recovery_navigation=self.recovery_navigator.context() if self.recovery_navigator else self.recovery_snapshot,
                    legacy_audit=self.legacy_audit,
                    fresh_attempt_archive=self.fresh_attempt_archive,
                    fresh_attempt_sources=self.fresh_attempt_sources,
                    fresh_attempt_ancestors=self.fresh_attempt_ancestors,
                    pending_submission=any(not item.get("receipt") for item in self.submissions.values()))
