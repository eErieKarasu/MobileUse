"""Action proposal sources share one execution/verification lifecycle."""
from core.schemas import Decision
from runtime.application import ModelBinding
from perception.observation import PixelObserver
from dataclasses import replace
from core.planning import EffectContract, EffectAssessment, Subgoal
from runtime.recovery import RecoveryLedger


class ModelSource:
    def __init__(self, adapter, observer=None):
        self.adapter = adapter
        self.binding = adapter.binding
        self.observer = observer or PixelObserver()
        self.target_key = None

    def context(self):
        return {'_model_binding': self.binding}

    def propose(self, engine, screen, observation, context, step):
        return engine._call('planner', step,
            lambda timeout: engine.model.decide(screen, context, timeout), self.binding.decision_schema, screen)

    def accept_effect(self, decision, guard, frame, *, dry_run):
        return False

    def check_guard(self, decision, guard):
        pass

    def validate_candidate(self, observation, decision):
        pass

    def before_dispatch(self, decision, fingerprint):
        pass

    def action_record(self):
        return None

    def dispatched(self, decision):
        pass

    def input_unknown(self):
        pass

    def complete(self, guard, observation):
        pass

    def result(self):
        return {}

    def signature(self, decision, screen):
        return decision.move.model_dump()

    def has_pending_effect(self):
        return False

    def guard_response_schema(self, context):
        return context['_model_binding'].guard_response_schema

    def prepare_final_review(self, context, decision):
        return context, decision

    def review(self, engine, screen, decision, context, step, *, phase='guard'):
        return engine._call(phase, step,
            lambda timeout: engine.guard_model.review(screen, decision, context, timeout),
            self.binding.guard_schema, response_schema=self.guard_response_schema(context))


class GoalSource(ModelSource):
    def __init__(self, adapter, observer=None, *, recovery_maximum=2):
        super().__init__(adapter, observer)
        self.session = adapter.session
        self.screen_size = None
        self.recovery = RecoveryLedger(recovery_maximum)

    def context(self):
        contract = EffectContract(self.session.pending['id'] if self.session.pending else None)
        return {'_model_binding': replace(self.binding, effect_contract=contract),
                'effect_contract': contract.context(), 'autonomy': self.session.context(),
                'recovery':self.recovery.context()}

    def propose(self, engine, screen, observation, context, step):
        self.screen_size = (screen.width, screen.height)
        turn = engine._call('planner', step,
            lambda timeout: engine.model.plan_task(screen, context, timeout), self.binding.decision_schema, screen,
            response_schema=context['_model_binding'].decision_response_schema)
        self.session.propose(turn)
        engine.log.event('autonomous_plan', step=step, **self.session.context())
        return turn

    def fixed_effect(self, workflow, observation):
        pending = self.session.pending
        effect = workflow.last_effect
        outcome = {'transition_verified': 'observed', 'no_effect': 'no_effect',
                   'unexpected': 'unexpected'}[effect.status] if effect else 'observed'
        return EffectAssessment(action_id=pending['id'] if pending else None,
            outcome=outcome if pending else 'none', subgoal_complete=False,
            evidence=('Fixed workflow recognized current scene: ' + observation.classified_scene) if pending else '')

    def fixed_decision(self, decision, workflow, observation):
        expected = self.fixed_subgoal(workflow)
        return self.binding.decision_schema.model_validate({
            **decision.model_dump(), **workflow.goal_fields(decision, observation), 'plan': None,
            'previous_effect': self.fixed_effect(workflow, observation),
            'expected_effect': expected.expected_evidence if expected else '',
        })

    @staticmethod
    def fixed_subgoal(workflow):
        node = workflow.node
        if node is None:
            return None
        expected = node.expected or 'Match workflow successor(s): ' + (', '.join(node.next) or node.id)[:760]
        return Subgoal(id=node.id, goal=node.reason, expected_evidence=expected)

    def accept_effect(self, decision, guard, frame, *, dry_run):
        self.session.check_effect(decision, guard)
        if not dry_run:
            self.session.commit_review(decision, guard, frame.fingerprint, record_scope=False)
            self.recovery.settle(self.session.journal,frame.width,frame.height)
        return guard.previous_effect.outcome == 'observed' or (
            guard.previous_effect.outcome == 'unexpected' and self.session.pending is None)

    def check_guard(self, decision, guard):
        self.session.compare_candidate(decision, guard)
        self.session.ensure_next_action(decision)
        if self.screen_size:
            self.recovery.check(decision,*self.screen_size)

    def before_dispatch(self, decision, fingerprint, *, stage=None, workflow=None):
        self.session.before_dispatch(decision, fingerprint, stage=stage,
                                     fixed_subgoal=self.fixed_subgoal(workflow) if workflow else None)

    def action_record(self):
        return self.session.pending

    def dispatched(self, decision):
        if decision.move.action != 'wait':
            self.session.dispatched()

    def input_unknown(self):
        self.session.input_unknown()

    def complete(self, guard, observation, *, workflow=None):
        self.session.rules.record_scope(self.session, guard, observation.frame.fingerprint)
        self.session.complete(guard, observation.frame.fingerprint,
                              fixed_subgoal=self.fixed_subgoal(workflow) if workflow else None)

    def result(self):
        return {'autonomy': self.session.result()}

    def signature(self, decision, screen):
        return {'move': decision.move.model_dump(), 'subgoal': self.session.plan.active_subgoal,
                'observed_transitions': sum(r['outcome'] in {'observed', 'unexpected'} for r in self.session.journal)}

    def has_pending_effect(self):
        return self.session.pending is not None

    def prepare_final_review(self, context, decision):
        current = {**context, **self.context()}
        # The effect already reviewed in this turn must not be assessed twice.
        # Dry-run retains its pending state and therefore retains that contract.
        if self.session.pending is None:
            decision = decision.model_copy(update={'previous_effect': EffectAssessment(
                action_id=None, outcome='none', subgoal_complete=False, evidence='')})
        return current, decision


class WorkflowSource(ModelSource):
    def __init__(self, adapter, workflow):
        super().__init__(adapter, workflow.observer)
        self.workflow = workflow

    @property
    def target_key(self):
        return self.workflow.target_key

    @target_key.setter
    def target_key(self, value):
        pass

    def context(self):
        return {**super().context(), 'workflow': self.workflow.context()}

    def propose(self, engine, screen, observation, context, step):
        turn = self.workflow.propose(observation)
        context['workflow'] = self.workflow.context()
        engine.log.event('workflow_observation', step=step, **self.workflow.context())
        return turn

    def validate_candidate(self, observation, decision):
        self.workflow.validate_candidate(observation, decision)

    def dispatched(self, decision):
        self.workflow.action_executed(decision)

    def complete(self, guard, observation):
        self.workflow.complete(observation)

    def result(self):
        result = {'workflow': self.workflow.result()}
        if callable(getattr(self.observer, 'stats', None)):
            result['observation_model'] = self.observer.stats()
        return result


def action_source(adapter, workflow=None, observer=None, *, recovery_maximum=2):
    if workflow is not None:
        if adapter.session is not None or observer is not None:
            raise ValueError('A workflow supplies its own observation/proposal source')
        return WorkflowSource(adapter, workflow)
    return GoalSource(adapter, observer, recovery_maximum=recovery_maximum) if adapter.session is not None else ModelSource(adapter, observer)
