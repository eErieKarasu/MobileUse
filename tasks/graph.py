"""Trusted, application-independent state transitions on verified observations."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import re
from typing import Literal

from core.schemas import Decision, TargetBounds
from perception.observation import ObservationError, ObservationProvider, ScreenObservation
from perception.types import MAX_VISUAL_JITTER_PX, Box
from tasks.workflow import ActionEffect, WorkflowViolation, validate_target_continuity


class WorkflowHandoff(WorkflowViolation):
    """Current observation has no local route, or a subflow yielded control."""

    def __init__(self, reason: str, *, navigation_only: bool = True):
        super().__init__(reason)
        self.navigation_only = navigation_only


@dataclass(frozen=True)
class ResourceStage:
    phase: Literal['prepare', 'commit']
    key: str

    def __post_init__(self):
        if self.phase not in {'prepare', 'commit'} or not self.key.strip():
            raise ValueError('Resource stage requires prepare/commit and a stable key')


@dataclass(frozen=True)
class SwipeInTarget:
    start: tuple[float, float]
    end: tuple[float, float]
    duration: int = 400

    def __post_init__(self):
        if (len(self.start) != 2 or len(self.end) != 2 or self.start == self.end or
                not all(0 <= value <= 1 for value in (*self.start, *self.end)) or
                type(self.duration) is not int or not 100 <= self.duration <= 2000):
            raise ValueError('A swipe needs distinct in-target endpoints and a 100–2000 ms duration')

    def arguments(self, bounds) -> dict:
        width, height = bounds.right - bounds.left - 1, bounds.bottom - bounds.top - 1
        start = bounds.left + round(width * self.start[0]), bounds.top + round(height * self.start[1])
        end = bounds.left + round(width * self.end[0]), bounds.top + round(height * self.end[1])
        if start == end:
            raise WorkflowViolation('Current target is too small for the configured swipe')
        return dict(x1=start[0], y1=start[1], x2=end[0], y2=end[1], duration=self.duration)


@dataclass(frozen=True)
class Node:
    id: str
    scene: str | None
    action: Literal['tap', 'swipe', 'back', 'finish', 'stop', 'select', 'call', 'return', 'handoff']
    reason: str
    target: str | None = field(default=None, kw_only=True)
    next: tuple[str, ...] = field(default=(), kw_only=True)
    when: Callable[[GraphWorkflow, ScreenObservation], bool] | None = field(default=None, kw_only=True)
    subflow: tuple[str, ...] = field(default=(), kw_only=True)
    review: bool = field(default=False, kw_only=True)
    resource: ResourceStage | None = field(default=None, kw_only=True)
    max_waits: int = field(default=2, kw_only=True)
    overlays: tuple[str, ...] = field(default=('not_observed',), kw_only=True)
    target_jitter: int = field(default=MAX_VISUAL_JITTER_PX, kw_only=True)
    label: str | None = field(default=None, kw_only=True)
    expected: str | None = field(default=None, kw_only=True)
    recover: bool = field(default=False, kw_only=True)
    max_visits: int | None = field(default=None, kw_only=True)
    swipe: SwipeInTarget | None = field(default=None, kw_only=True)


@dataclass
class PendingTransition:
    node: Node
    before: str
    waits: int = 0

    @property
    def action(self) -> str:
        return self.node.target or self.node.id


class GraphWorkflow:
    local_verification = False

    """Evaluate current-frame predicates and propose at most one physical input."""

    def __init__(self, observer: ObservationProvider, nodes: tuple[Node, ...],
                 entries: tuple[str, ...], *, id: str):
        self.id = id
        self.observer = observer
        self.nodes = {node.id: node for node in nodes}
        if not entries or len(self.nodes) != len(nodes):
            raise ValueError('Workflow needs entries and distinct node IDs')
        self._check_references(entries)
        for node in nodes:
            self._check_node(node)
        self.entries = entries
        self.candidates = entries
        self.stack: list[tuple[str, ...]] = []
        self.visits: dict[str, int] = {}
        self.state: dict = {}
        self.node: Node | None = None
        self.pending: PendingTransition | None = None
        self.observation: ScreenObservation | None = None
        self.planned_label = ''
        self.last_effect: ActionEffect | None = None
        self.completion_outcome: str | None = None
        self.yielded = False
        self.handoff_candidates: tuple[str, ...] = ()
        self.unknown_input: dict | None = None

    def _check_references(self, names):
        if len(set(names)) != len(names) or any(name not in self.nodes for name in names):
            raise ValueError('Workflow references an unknown or duplicate node')

    def _check_node(self, node):
        if (not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', node.id) or not 0 < len(node.reason) <= 500 or node.max_waits < 0 or
                (node.expected is not None and not 0 < len(node.expected) <= 800) or
                not 0 <= node.target_jitter <= MAX_VISUAL_JITTER_PX or (node.max_visits is not None and node.max_visits < 1) or
                not node.overlays or not set(node.overlays) <= {'present', 'not_observed'}):
            raise ValueError('Invalid workflow node: ' + node.id)
        if node.action not in {'tap', 'swipe', 'back', 'finish', 'stop', 'select', 'call', 'return', 'handoff'}:
            raise ValueError('Unsupported workflow action: ' + node.action)
        if node.action in {'tap', 'swipe'} and not node.target:
            raise ValueError('Tap and swipe nodes need an observation target')
        if node.action == 'finish' and not (node.target or node.scene or node.when):
            raise ValueError('Finish nodes need an observation target or an explicit scene predicate')
        if (node.action == 'swipe') != (node.swipe is not None):
            raise ValueError('Swipe nodes need explicit swipe geometry')
        if node.action in {'tap', 'swipe', 'back', 'select', 'call'} and not node.next:
            raise ValueError('A workflow transition needs explicit successor nodes')
        if node.action == 'call' and not node.subflow:
            raise ValueError('A call node needs subflow entries')
        if node.resource and (node.action != 'tap' or node.recover):
            raise ValueError('Resource stages must be taps with no model recovery of the pending transition')
        self._check_references(node.next)
        self._check_references(node.subflow)

    def validate_request(self, request) -> None:
        if request is None and any(node.resource for node in self.nodes.values()):
            raise ValueError('Resource workflow requires an explicit host authorization contract')

    def for_request(self, request) -> GraphWorkflow:
        return self

    def goal_fields(self, decision: Decision, observation: ScreenObservation) -> dict:
        """Supply generic goal fields; adapters may provide their own wire shape."""
        return dict(operation={'wait': 'observe', 'stop': 'none', 'finish': 'none'}.get(
            decision.move.action, 'navigation'), cost=dict(capability=None, units=0, resources=[],
            requires_receipt=False, evidence=''))

    def resource_stage(self, decision: Decision, observation: ScreenObservation) -> ResourceStage | None:
        return self.node.resource if self.node else None

    def requires_review(self, decision: Decision) -> bool:
        return bool(self.node and self.node.review)

    def dispatch_stage(self, decision: Decision, observation: ScreenObservation) -> ResourceStage | None:
        declared = self.node.resource if self.node else None
        stage = self.resource_stage(decision, observation)
        if ((declared is None) != (stage is None) or (stage and stage.phase != declared.phase)):
            raise WorkflowViolation('Resource stage does not match its declared workflow node')
        return stage

    @property
    def target_key(self) -> str | None:
        return self.planned_label or None

    def project(self, observation: ScreenObservation) -> ScreenObservation:
        return observation

    def current_observation(self, observation: ScreenObservation) -> ScreenObservation:
        projected = self.project(observation)
        if projected is not observation:
            if projected.frame != observation.frame or projected.observer_id != observation.observer_id:
                raise WorkflowViolation('Workflow projection changed the observed frame or provider')
            try:
                projected = ScreenObservation.model_validate(projected)
            except ValueError as exc:
                raise WorkflowViolation('Workflow projection contains invalid evidence') from exc
        return projected

    def _matches(self, node: Node, observation: ScreenObservation) -> bool:
        if (observation.scene_status != 'known' or node.scene not in {None, observation.scene_id} or
                observation.overlay_state not in node.overlays or
                (node.when is not None and not node.when(self, observation))):
            return False
        if node.target:
            try:
                element = observation.element(node.target)
            except ObservationError:
                return False
            return (element.occluded is not True and (node.action not in {'tap', 'swipe'} or element.enabled is not False)
                    and not observation.uncertain_for({node.target}))
        if node.action == 'finish' and not any(item.region is not None for item in observation.evidence):
            return False
        return not observation.uncertain_for(set())

    def _match(self, ids: tuple[str, ...], observation: ScreenObservation) -> Node | None:
        return next((self.nodes[id] for id in ids if self._matches(self.nodes[id], observation)), None)

    def effect(self, observation: ScreenObservation) -> ActionEffect | None:
        if self.pending is None:
            return None
        current = self.current_observation(observation)
        pending = self.pending
        page = current.classified_scene
        expected_scenes = {self.nodes[id].scene for id in pending.node.next}
        status = ('transition_verified' if self._match(pending.node.next, current) is not None else
                  'no_effect' if page in {pending.before, 'unknown'} | expected_scenes else 'unexpected')
        return ActionEffect(action=pending.action, before=pending.before, after=page,
            status=status, screenshot_fingerprint=current.frame.fingerprint)

    def transition_observed(self, node: Node) -> None:
        """Update application facts only after the expected postcondition."""

    def action_dispatched(self, node: Node) -> None:
        """Remember application side effects without granting new authority."""

    def _control(self, action: str, reason: str, *, wait_seconds: float = 1.0) -> Decision:
        self.planned_label = ''
        return Decision(move={'action': action, 'args': {'seconds': wait_seconds} if action == 'wait' else {}},
                        reason=reason, observation=self.observation.classified_scene, target='',
                        target_bounds=None, confidence=0.99, risks=[], completion_evidence='')

    def propose(self, observation: ScreenObservation) -> Decision:
        try:
            return self.propose_local(observation)
        except WorkflowHandoff as exc:
            return self._control('stop', str(exc))

    def propose_local(self, observation: ScreenObservation) -> Decision:
        self.observation = current = self.current_observation(observation)
        self.last_effect = None
        self.planned_label = ''
        self.node = None
        if self.unknown_input is not None:
            return self._control('stop', 'Previous input outcome is unknown; input will not be replayed')
        if self.yielded:
            if self._match(self.handoff_candidates, current) is None:
                raise WorkflowHandoff('Fixed subflow yielded to the goal planner', navigation_only=False)
            self.yielded = False
            self.candidates, self.handoff_candidates = self.handoff_candidates, ()
        if self.pending:
            pending = self.pending
            effect = self.last_effect = self.effect(observation)
            if effect.status == 'no_effect' and pending.waits < pending.node.max_waits:
                pending.waits += 1
                return self._control('wait', 'Waiting for the previous action; no duplicate input')
            if effect.status != 'transition_verified':
                if pending.node.recover:
                    self.pending = None
                    self.candidates = self.entries
                    self.stack.clear()
                    raise WorkflowHandoff('Expected transition not observed after ' + pending.action)
                return self._control('stop', 'Action effect not observed; input will not be replayed')
            self.transition_observed(pending.node)
            self.pending = None
            self.candidates = pending.node.next
        candidates = self.candidates
        stack = self.stack.copy()
        for _ in range(len(self.nodes) + 1):
            node = self._match(candidates, current)
            if node is None:
                raise WorkflowHandoff('No fixed workflow node matches the current scene or required evidence')
            if node.max_visits is not None and self.visits.get(node.id, 0) >= node.max_visits:
                return self._control('stop', 'Workflow node visit limit reached: ' + node.id)
            self.node = node
            if node.action == 'call':
                if len(stack) >= len(self.nodes):
                    raise WorkflowViolation('Workflow call depth exceeded the graph bound')
                stack.append(node.next)
                candidates = node.subflow
            elif node.action == 'return':
                if not stack:
                    raise WorkflowViolation('Workflow return has no caller')
                candidates = stack.pop()
            elif node.action == 'select':
                candidates = node.next
            elif node.action == 'handoff':
                if stack:
                    raise WorkflowViolation('A subflow must return before yielding the goal')
                self.yielded = True
                self.handoff_candidates = node.next
                raise WorkflowHandoff(node.reason, navigation_only=False)
            else:
                self.candidates, self.stack = candidates, stack
                return self._decision(node, current)
        raise WorkflowViolation('Workflow control transitions exceeded the graph bound')

    def await_receipt(self, observation: ScreenObservation) -> Decision:
        self.observation = self.current_observation(observation)
        self.node = None
        self.last_effect = self.effect(observation)
        return self._control('wait', 'Verify the prior resource input without repeating it')

    def wait_for_receipt(self, observation: ScreenObservation) -> ActionEffect:
        effect = self.effect(observation)
        if not effect or effect.status == 'unexpected' or self.pending.waits >= self.pending.node.max_waits:
            raise WorkflowViolation('Resource input has no expected local receipt; input will not be replayed')
        self.pending.waits += 1
        return effect

    def _decision(self, node: Node, observation: ScreenObservation) -> Decision:
        if node.action == 'stop':
            return self._control('stop', node.reason)
        self.planned_label = node.target or ''
        element = observation.element(node.target) if node.target else None
        bounds = element.bounds if element is not None else None
        if node.action == 'finish' and bounds is None:
            regions = [item.region for item in observation.evidence if item.region is not None]
            bounds = Box(left=min(r.left for r in regions), top=min(r.top for r in regions),
                         right=max(r.right for r in regions), bottom=max(r.bottom for r in regions))
        arguments = {}
        if node.action == 'tap':
            arguments = dict(zip(('x', 'y'), bounds.center))
        elif node.action == 'swipe':
            arguments = node.swipe.arguments(bounds)
        return Decision(move={'action': node.action, 'args': arguments}, reason=node.reason,
            observation=observation.classified_scene, target=node.label or (element.name or node.target if element else ''),
            target_bounds=TargetBounds(left=bounds.left, top=bounds.top, right=bounds.right - 1,
                                       bottom=bounds.bottom - 1) if bounds else None,
            confidence=0.99, risks=[], completion_evidence=node.reason if node.action == 'finish' else '')

    def validate_candidate(self, observation: ScreenObservation, decision: Decision) -> None:
        if decision.move.action == 'wait':
            return
        current = self.current_observation(observation)
        before = self.observation
        if self.node is None or before is None:
            raise WorkflowViolation('Workflow has no current candidate')
        if self.node.action == 'finish' and self.node.target is None:
            # Both frames must satisfy the terminal predicate. A transition between
            # two eligible scenes needs no control or coordinate continuity.
            if (before.observer_id != current.observer_id or
                    (before.frame.width, before.frame.height) != (current.frame.width, current.frame.height)):
                raise WorkflowViolation('Completion observation provider or geometry changed')
        elif current.scene_id != before.scene_id or current.overlay_state != before.overlay_state:
            raise WorkflowViolation('Workflow page changed before dispatch')
        if not self._matches(self.node, current):
            raise WorkflowViolation('Workflow page changed before dispatch')
        if self.node.target:
            validate_target_continuity(self.observation, current, self.node.target, decision,
                                       tolerance=self.node.target_jitter)

    def action_executed(self, decision: Decision) -> None:
        if decision.move.action in {'tap', 'swipe', 'back'}:
            node = self.node
            self.pending = PendingTransition(node, self.observation.classified_scene)
            self.visits[node.id] = self.visits.get(node.id, 0) + 1
            self.action_dispatched(node)

    def input_unknown(self, decision: Decision, fingerprint: str) -> None:
        if decision.move.action in {'tap', 'swipe', 'back'}:
            self.unknown_input = dict(node=self.node.id, move=decision.move.model_dump(),
                                      frame_fingerprint=fingerprint)

    def complete(self, observation: ScreenObservation) -> None:
        if self.pending or self.stack or self.node is None or self.node.action != 'finish':
            raise WorkflowViolation('Workflow completion has unfinished transitions')
        current = self.current_observation(observation)
        if not self._matches(self.node, current):
            raise WorkflowViolation('Workflow completion has no current terminal evidence')
        self.observation = current
        self.completion_outcome = 'completed' if self.visits else 'already_done'

    def context(self) -> dict:
        return dict(id=self.id, observation=self.observation.model_dump() if self.observation else None,
            node=self.node.id if self.node else None, planned_target=self.planned_label,
            pending_action=self.pending.action if self.pending else None,
            effect=self.last_effect.model_dump() if self.last_effect else None, subflow_depth=len(self.stack),
            visits=dict(self.visits), yielded=self.yielded, unknown_input=self.unknown_input)

    def result(self) -> dict:
        return {**self.context(), 'completion_outcome': self.completion_outcome,
                'observer_fingerprint': self.observer.fingerprint}
