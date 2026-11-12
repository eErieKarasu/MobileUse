"""One progress journal and resource ledger for all goal-driven applications."""
from __future__ import annotations

from copy import deepcopy
import hashlib
from core.contracts import ActionClaim, TaskContract
from core.planning import PlanProposal


class SessionViolation(ValueError):
    pass


class StateResyncRequired(SessionViolation):
    """Discard this proposal and observe again. Never replay a device input."""


class GoalSession:
    def __init__(self, contract: TaskContract, rules):
        self.request = TaskContract.model_validate_json(contract.model_dump_json())
        self.request_hash = hashlib.sha256(self.request.model_dump_json().encode()).hexdigest()
        self.rules = rules
        self.plan = None
        self.plan_history = []
        self.revisions = 0
        self.verified = {}
        self.subgoal_history = []
        self.pending = None
        self.transaction = None
        self.journal = []
        self.attempted, self.observed, self.spent = {}, {}, {}
        self.completion_outcome = None
        self.checked_scopes = {}

    def context(self):
        return deepcopy(dict(mode="autonomous", contract=self.request.model_dump(),
            contract_sha256=self.request_hash, plan=self.plan.model_dump() if self.plan else None,
            plan_revisions=self.revisions, verified_subgoals=self.verified,
            pending_action=self.pending, resource_transaction=self.transaction,
            journal=self.journal[-16:], actions_recorded=len(self.journal),
            attempted=self.attempted, observed=self.observed, spent=self.spent,
            checked_scopes=self.checked_scopes, subgoal_history=self.subgoal_history[-16:],
            completion_outcome=self.completion_outcome))

    def propose(self, turn):
        self._check_effect(turn.previous_effect)
        proposed = turn.plan or self.plan
        if proposed is None:
            raise StateResyncRequired('No current plan: the first action needs an initial plan')
        # Model-authored descriptions are revisable interpretations. Executed
        # actions retain their original subgoal snapshot in the input journal.
        identity = lambda p: tuple(s.id for s in p.subgoals)
        revisions = self.revisions + int(self.plan is None or identity(self.plan) != identity(proposed))
        if revisions > self.request.max_plan_revisions:
            raise SessionViolation("Autonomous plan revision budget exhausted")
        if turn.move.action in {'tap', 'swipe', 'back'} and not turn.expected_effect.strip():
            raise SessionViolation("Autonomous action needs an expected observable effect")
        if self.plan is None or self.plan != proposed:
            self.plan_history.append(dict(previous=self.plan.model_dump() if self.plan else None,
                proposed=proposed.model_dump(), route_revisions=revisions))
        self.plan = PlanProposal.model_validate_json(proposed.model_dump_json())
        self.revisions = revisions

    def _check_effect(self, effect):
        if self.pending is None:
            if effect.outcome != 'none' or effect.action_id is not None or effect.subgoal_complete:
                raise StateResyncRequired("No pending action: synchronize the current effect contract")
        elif effect.action_id != self.pending['id'] or effect.outcome == 'none':
            raise StateResyncRequired("Effect must refer only to the host's current pending action ID")

    def check_effect(self, turn, guard):
        self._check_effect(turn.previous_effect)
        self._check_effect(guard.previous_effect)

    def check_guard(self, turn, guard):
        self.check_effect(turn, guard)
        self.compare_candidate(turn, guard)

    def compare_candidate(self, turn, guard):
        if not guard.within_goal or guard.operation != turn.operation:
            raise SessionViolation("Independent guard rejected task scope or operation classification")
        left, right = self.rules.claim(turn), self.rules.claim(guard)
        if left.model_dump(exclude={'evidence'}) != right.model_dump(exclude={'evidence'}):
            raise SessionViolation("Planner and guard disagree about the resource quantity or cost")
        self.rules.compare(turn, guard)

    def ensure_next_action(self, turn, *, stage=None):
        if self.pending and self.pending['claim']['requires_receipt'] and turn.move.action not in {'wait', 'stop'}:
            raise StateResyncRequired('Resource result remains unconfirmed: observe, wait or stop; do not resend input')
        if self.transaction and turn.move.action not in {'wait', 'stop'}:
            if not stage or stage.phase != 'commit' or self.transaction['state'] != 'ready':
                raise SessionViolation('Open resource transaction permits only its verified confirmation')

    def commit_review(self, turn, guard, fingerprint, *, record_scope=True):
        """Commit an observed past effect, independently of the next action's approval."""
        self.check_effect(turn, guard)
        self.commit_observation(guard.previous_effect, fingerprint, basis='independent_review')
        if record_scope:
            self.rules.record_scope(self, guard, fingerprint)

    def commit_observation(self, effect, fingerprint, *, basis='planner_next_observation'):
        """Settle an effect without inventing a guard verdict for ordinary navigation."""
        self._check_effect(effect)
        if self.pending and self.pending['claim']['requires_receipt'] and basis != 'independent_review':
            raise SessionViolation('Resource receipts require execution-specific evidence review')
        self._record_observation(effect, fingerprint, basis)

    def commit_workflow_receipt(self, effect, fingerprint):
        self._check_effect(effect)
        pending = self.pending
        if (not pending or pending.get('origin') != 'workflow' or
                not pending['claim']['requires_receipt'] or pending['dispatch_status'] != 'runtime_returned' or
                effect.outcome != 'observed' or not effect.evidence):
            raise SessionViolation('Local resource receipt does not match an executed workflow action')
        self._record_observation(effect, fingerprint, 'local_workflow_receipt')

    def _record_observation(self, effect, fingerprint, basis):
        if self.pending:
            claim = ActionClaim.model_validate(self.pending['claim'])
            self.journal[-1].setdefault('effect_observations', []).append(dict(
                frame_fingerprint=fingerprint, assessment=effect.model_dump(), basis=basis))
            if effect.outcome == 'observed':
                stage = self.pending.get('resource_stage')
                if stage and stage['phase'] == 'prepare':
                    self.transaction['state'] = 'ready'
                elif stage:
                    self.transaction = None
                if claim.capability and not (stage and stage['phase'] == 'prepare'):
                    self.observed[claim.capability] = self.observed.get(claim.capability, 0) + claim.units
                if effect.subgoal_complete and not (stage and stage['phase'] == 'prepare'):
                    self.verified[self.pending['subgoal']['id']] = dict(definition=self.pending['subgoal'],
                        evidence=effect.evidence, frame_fingerprint=fingerprint)
                self.journal[-1].update(outcome='observed', evidence=effect.evidence, verified_frame=fingerprint)
                self.pending = None
            elif not claim.requires_receipt:
                # Unexpected navigation is an observation for the next ReAct turn.
                # Keep its input facts and assessment without pretending a goal completed.
                self.journal[-1].update(outcome=effect.outcome, evidence=effect.evidence, verified_frame=fingerprint)
                self.pending = None
            else:
                self.pending['waits'] += 1
                self.journal[-1].update(outcome=effect.outcome, evidence=effect.evidence)
                if self.pending['waits'] > self.request.max_effect_waits:
                    raise SessionViolation("Action effect wait budget exhausted")

    def validate_claim(self, claim, *, stage=None, operation=None):
        claim = ActionClaim.model_validate_json(claim.model_dump_json())
        if stage:
            if not claim.requires_receipt:
                raise SessionViolation('Resource stages require a receipt for each physical input')
            if stage.phase == 'commit':
                prior = self.transaction
                if (prior is None or prior['state'] != 'ready' or prior['key'] != stage.key or
                        prior['operation'] != operation or prior['claim'] != claim.model_dump(exclude={'evidence'})):
                    raise SessionViolation('Confirmation does not match the active resource reservation')
                return claim
            if self.transaction is not None:
                raise SessionViolation('A resource reservation is already active')
        caps = {v.capability: v.maximum for v in self.request.capabilities}
        limits = {v.resource: v.maximum for v in self.request.resources}
        if claim.capability and self.attempted.get(claim.capability, 0) + claim.units > caps.get(claim.capability, 0):
            raise SessionViolation("Task capability budget exhausted or not authorized")
        for item in claim.resources:
            if item.amount is None or self.spent.get(item.resource, 0) + item.amount > limits.get(item.resource, 0):
                raise SessionViolation("Unknown resource amount or task resource budget exceeded")
        return claim

    def before_dispatch(self, turn, fingerprint, *, stage=None, fixed_subgoal=None):
        if turn.move.action == 'wait':
            return
        self.ensure_next_action(turn, stage=stage)
        if self.pending and self.pending['claim']['requires_receipt']:
            raise SessionViolation("Resource effect remains unverified")
        subgoal = fixed_subgoal or next(s for s in self.plan.subgoals if s.id == self.plan.active_subgoal)
        claim = self.validate_claim(self.rules.claim(turn), stage=stage, operation=turn.operation)
        if subgoal.id in self.verified:
            self.subgoal_history.append(dict(id=subgoal.id, prior=self.verified.pop(subgoal.id),
                reason='Current independently reviewed action revisits this subgoal', frame_fingerprint=fingerprint))
        if not stage or stage.phase == 'prepare':
            if claim.capability:
                self.attempted[claim.capability] = self.attempted.get(claim.capability, 0) + claim.units
            for item in claim.resources:
                self.spent[item.resource] = self.spent.get(item.resource, 0) + item.amount
        record = dict(id=f'action-{len(self.journal)+1}', subgoal=subgoal.model_dump(),
            operation=turn.operation, claim=claim.model_dump(), move=turn.move.model_dump(),
            expected_effect=turn.expected_effect, frame_fingerprint=fingerprint,
            dispatch_status='requested', outcome='dispatch_requested', waits=0)
        if fixed_subgoal is not None:
            record['origin'] = 'workflow'
        if stage:
            if stage.phase == 'prepare':
                self.transaction = dict(id=record['id'], key=stage.key, state='preparing',
                    operation=turn.operation, claim=claim.model_dump(exclude={'evidence'}))
            else:
                self.transaction['state'] = 'submitting'
            record['resource_stage'] = dict(id=self.transaction['id'], key=stage.key, phase=stage.phase)
        self.journal.append(record)
        self.pending = deepcopy(record)

    def dispatched(self):
        if self.pending:
            self.pending['dispatch_status'] = self.journal[-1]['dispatch_status'] = 'runtime_returned'
            self.pending['outcome'] = self.journal[-1]['outcome'] = 'runtime_returned'

    def input_unknown(self):
        if self.pending:
            self.pending['dispatch_status'] = self.journal[-1]['dispatch_status'] = 'unknown'
            self.pending['outcome'] = self.journal[-1]['outcome'] = 'unknown'

    def complete(self, guard, fingerprint, *, fixed_subgoal=None):
        if self.pending or self.transaction:
            raise SessionViolation("Completion has an unverified action")
        self.rules.validate_completion(self, guard)
        self.completion_outcome = 'completed' if any(r['outcome'] in {'observed','unexpected'} for r in self.journal) else 'already_done'
        active = fixed_subgoal or next(s for s in self.plan.subgoals if s.id == self.plan.active_subgoal)
        self.verified[active.id] = dict(definition=active.model_dump(), evidence=guard.reason, frame_fingerprint=fingerprint)

    def complete_workflow(self, subgoal, evidence, fingerprint):
        if self.pending or self.transaction or self.attempted != self.observed:
            raise SessionViolation('Local completion has unverified actions or resource totals')
        self.completion_outcome = 'completed' if self.observed else 'already_done'
        self.verified[subgoal.id] = dict(definition=subgoal.model_dump(), evidence=evidence,
                                        frame_fingerprint=fingerprint)

    def result(self):
        return {**self.context(), 'journal': deepcopy(self.journal), 'subgoal_history': deepcopy(self.subgoal_history),
                'plan_history': deepcopy(self.plan_history)}
