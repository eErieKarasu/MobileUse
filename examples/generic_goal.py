"""Application-independent goal example. All UI and model replies are synthetic.

Run: python -m examples.generic_goal --output-dir data/examples/generic-goal
No Android device, network, credentials, or BrownDust2 imports are used.
"""
from __future__ import annotations
import argparse
import io
import json
from pathlib import Path
from PIL import Image, ImageDraw
from core.contracts import ActionClaim, TaskContract, GoalDecision, GoalGuard
from core.planning import EffectAssessment, PlanProposal, Subgoal
from core.schemas import TargetBounds
from models.base import Reply
from app_automation.config import GameConfig
from perception.observation import Evidence, FrameInfo, ScreenObservation, VisualElement
from perception.screenshot import Screenshot
from perception.types import Box
from settings import Settings, Limits
from tasks.runner import run_tasks

PACKAGE = 'com.example.memory.preferences'


def empty_claim():
    return ActionClaim(capability=None, units=0, resources=[], requires_receipt=False, evidence='')


def build_project(root):
    folder = root / 'skills/example-goal'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'SKILL.md').write_text('---\nname: example-goal\ndescription: Synthetic generic goal\n---\n'
        'Follow the supplied goal. Observe results. Do not spend resources or expand authorization.\n')
    (folder / 'runtime.yaml').write_text(json.dumps(dict(name='example-goal', game_id='preferences',
        package=PACKAGE, task_id='goal_request', mode='autonomous')))
    return GameConfig.model_validate(dict(game=dict(name='Memory preferences', package=PACKAGE),
        autonomous=dict(id='goal_request', skill='example-goal', goal='Explicit goal supplied at runtime')))


class MemoryUI:
    """Test application, independent of the planner. Animated target background."""
    def __init__(self, *, animate=True, fault=None):
        self.animate, self.fault = animate, fault
        self.done, self.captures, self.actions, self.frames = False, 0, [], {}
        self.closed = False

    def set_deadline(self, deadline):
        pass

    def assert_foreground(self, package):
        if package != PACKAGE:
            raise ValueError('Wrong synthetic application')

    def screenshot(self):
        self.captures += 1
        image = Image.new('RGB', (720, 1000), '#152738')
        draw = ImageDraw.Draw(image)
        bounds = Box(left=160, top=350, right=560, bottom=460)
        if self.fault == 'moved' and self.captures >= 2:
            bounds = Box(left=260, top=350, right=660, bottom=460)
        color = (20 + (self.captures * 35) % 200, 70, 100) if self.animate else (30, 70, 100)
        draw.rectangle((bounds.left, bounds.top, bounds.right-1, bounds.bottom-1), fill=color)
        text = 'Saved' if self.done else 'Apply preference'
        draw.text((bounds.left+20, bounds.top+40), text, fill='white')
        overlay = self.fault == 'popup' and self.captures >= 2
        if overlay:
            draw.rectangle((80, 200, 680, 700), fill='white')
            draw.text((100, 240), 'Unknown confirmation', fill='black')
        stream = io.BytesIO(); image.save(stream, format='PNG')
        frame = Screenshot.from_png(stream.getvalue())
        evidence = Evidence(source='ui_tree', producer='synthetic-memory-ui', frame_fingerprint=frame.fingerprint,
                            region=bounds, detail='Synthetic UI snapshot; no live accessibility collection')
        element = VisualElement(id='current-target', key='current', bounds=bounds,
            role='text' if self.done else 'button', name=text, text=text, enabled=True, occluded=overlay,
            evidence=[evidence])
        self.frames[frame.fingerprint] = ScreenObservation(frame=FrameInfo.from_screen(frame),
            observer_id='synthetic-ui-v1', scene_id='saved' if self.done else 'settings', scene_status='known',
            overlay_state='present' if overlay else 'not_observed', elements=[element])
        return frame

    def tap(self, x, y):
        self.actions.append((x, y))
        if self.fault != 'no_effect':
            self.done = True

    def wait(self, seconds):
        pass


class MemoryObserver:
    id = fingerprint = 'synthetic-ui-v1'
    def __init__(self, ui):
        self.ui = ui
    def observe(self, screen):
        # Rebind capture time on repeated identical pixels, as a real provider must.
        return self.ui.frames[screen.fingerprint].model_copy(update={'frame': FrameInfo.from_screen(screen)})
    def close(self):
        self.ui.closed = True


def previous_effect(observation, context):
    pending = context['autonomy']['pending_action']
    return EffectAssessment(action_id=pending['id'] if pending else None,
        outcome=('observed' if observation.scene_id == 'saved' else 'no_effect') if pending else 'none',
        subgoal_complete=False, evidence=observation.scene_id if pending else '')


class ScriptedPlanner:
    """Contract test double; this does not demonstrate model autonomy."""
    def plan_task(self, screen, context, timeout):
        observation = ScreenObservation.model_validate(context['observation'])
        element = observation.elements[0]
        done = observation.scene_id == 'saved'
        box = element.bounds
        turn = GoalDecision(move=dict(action='finish' if done else 'tap', args={} if done else
            dict(zip(('x', 'y'), box.center))), reason='Synthetic contract fixture', observation=observation.scene_id,
            target=element.name, target_bounds=TargetBounds(left=box.left, top=box.top, right=box.right-1, bottom=box.bottom-1),
            confidence=0.99, risks=[], completion_evidence='Saved is visible' if done else '',
            plan=PlanProposal(subgoals=[Subgoal(id='apply', goal='Apply requested setting', expected_evidence='Saved visible')],
                active_subgoal='apply', revision_reason='Initial goal'), previous_effect=previous_effect(observation, context),
            operation='none' if done else 'navigation', cost=empty_claim(), expected_effect='Saved becomes visible')
        return Reply(turn.model_dump_json(), 0, {})


class ScriptedGuard:
    """Reads the supplied current synthetic observation, not planner assertions."""
    def __init__(self):
        self.phases = []
    def review(self, screen, decision, context, timeout):
        self.phases.append(context.get('verification_phase', 'guard'))
        observation = ScreenObservation.model_validate(context['observation'])
        element = observation.elements[0]
        box, candidate = element.bounds, decision.target_bounds
        unchanged = (candidate is not None and box == Box(left=candidate.left, top=candidate.top,
            right=candidate.right+1, bottom=candidate.bottom+1) and element.name == decision.target)
        safe = observation.overlay_state == 'not_observed' and element.occluded is False and unchanged
        verdict = GoalGuard(allow=safe, screen_safe=safe, target_safe=safe, risks=[], resource='none',
            reason='Synthetic current target evidence', completion_verified=observation.scene_id=='saved',
            same_page=True, target_unchanged=unchanged, background_only_change=safe, within_goal=True,
            operation='none' if decision.move.action=='finish' else 'navigation', cost=empty_claim(),
            previous_effect=previous_effect(observation, context))
        return Reply(verdict.model_dump_json(), 0, {})


def run(root, *, ui=None, goal='Apply my requested preference'):
    ui = ui or MemoryUI()
    game = build_project(root)
    guard = ScriptedGuard()
    result = run_tasks(ui, ScriptedPlanner(), guard, Settings(limits=Limits(settle_seconds=0)),
        game, 'preferences', root/'logs', project_root=root, autonomous_request=TaskContract(goal=goal),
        observer=MemoryObserver(ui))[0]
    return result, ui, guard


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    result, ui, guard = run(args.output_dir)
    report = dict(status=result['status'], inputs=len(ui.actions), final_reviews=guard.phases.count('final_action_preconditions'),
        device_used=False, remote_model_used=False, scripted_planner=True, scripted_guard=True,
        unattended_device_verified=False, log_dir=result['log_dir'])
    (args.output_dir/'verification.json').write_text(json.dumps(report, indent=2)+'\n')
    print(json.dumps(report, indent=2))
    return 0 if result['status']=='completed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
