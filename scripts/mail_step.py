#!/usr/bin/env python3
"""One supervised screenshot/action at a time. Never plans or loops over game inputs."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

def discover_project(script_path: Path) -> Path:
    """Locate the checkout containing this project skill, independent of cwd."""
    for candidate in script_path.resolve().parents:
        if (candidate / 'main.py').is_file() and (candidate / 'src/mobile/device.py').is_file():
            return candidate
    return Path.cwd()


DEFAULT_PROJECT = discover_project(Path(__file__))
PACKAGE = 'com.neowizgames.game.browndust2'
INTENTS = {'navigate-mail': '进入普通邮箱', 'claim-all': '领取普通邮件中的免费奖励',
           'dismiss-rewards': '关闭已领取奖励的展示'}


def atomic_json(path, data):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def validate_reference(run, latest, reference, max_age):
    if latest.get('consumed'):
        raise ValueError('Reference already used for input; inspect a new observation')
    expected = (run / latest['name']).resolve()
    if reference.resolve() != expected or expected.parent != run.resolve():
        raise ValueError('Reference must be this run\'s latest observation')
    if not 0 <= time.time() - latest['created_epoch'] <= max_age:
        raise ValueError('Reference expired; observe again before deciding')
    data = expected.read_bytes()
    if hashlib.sha256(data).hexdigest() != latest['sha256']:
        raise ValueError('Reference image changed on disk')
    return data


class Session:
    def __init__(self, project, run=None):
        self.project = project.resolve()
        if not (self.project / 'src/mobile/device.py').is_file():
            raise ValueError('MobileUse project missing; pass --project to its current location')
        sys.path.insert(0, str(self.project / 'src'))
        from app_automation.composition import application_adapter
        from core.schemas import Decision
        from core.settings import load_settings
        from mobile.actions import execute
        from mobile.adb import ADB
        from mobile.device import MobileRuntime
        from perception.screenshot import Screenshot
        from runtime.policy import SafetyPolicy
        from runtime.runlog import RunLog
        self.Screen, self.Decision, self.execute = Screenshot, Decision, execute
        config = self.project / 'config.local.yaml'
        if not config.is_file():
            config = self.project / 'config.yaml'
        self.settings = load_settings(config)
        self.policy = SafetyPolicy(adapter=application_adapter('browndust2'))
        adb = ADB(self.settings.device.adb_path, self.settings.device.serial,
                  self.settings.device.timeout_seconds)
        self.device = MobileRuntime(adb)
        if run is None:
            serial = adb.connect()
            self.run = RunLog(self.project / 'logs', 'browndust2_skill', 'mail_reward').path.resolve()
            self.meta = {'version': 1, 'project': str(self.project), 'package': PACKAGE,
                         'serial': serial, 'created_epoch': time.time(), 'status': 'running',
                         'mode': 'codex_visual_supervision', 'inputs': 0, 'claim_attempted': False}
            self.save()
            self.event('supervised_run_start', package=PACKAGE, serial=serial)
        else:
            self.run = run.resolve()
            if not self.run.is_relative_to(self.project / 'logs'):
                raise ValueError('Run must be inside this project\'s logs directory')
            self.meta = json.loads((self.run / 'session.json').read_text())
            if self.meta.get('project') != str(self.project) or self.meta.get('package') != PACKAGE:
                raise ValueError('Run project/package mismatch')
            if self.meta.get('status') == 'completed':
                raise ValueError('Run already completed; create a new observation run')
            if adb.serial and adb.serial != self.meta['serial']:
                raise ValueError('Configured device changed; refusing to switch devices')
            adb.serial = self.meta['serial']
            adb.connect()
        self.remaining()
        self.device.set_deadline(time.monotonic() + self.remaining())

    def remaining(self):
        remaining = self.settings.limits.max_seconds - (time.time() - self.meta['created_epoch'])
        if remaining <= 0:
            raise ValueError('Session deadline reached; inspect state before starting a new run')
        return remaining

    def save(self):
        atomic_json(self.run / 'session.json', self.meta)

    def event(self, event, **fields):
        with (self.run / 'actions.jsonl').open('a', encoding='utf-8') as out:
            out.write(json.dumps({'timestamp': datetime.now().astimezone().isoformat(),
                                 'event': event, **fields}, ensure_ascii=False) + '\n')
            out.flush()
            os.fsync(out.fileno())

    def observe(self):
        self.remaining()
        screen = self.device.screenshot()
        name = 'observation_' + uuid4().hex[:12] + '.png'
        (self.run / name).write_bytes(screen.png)
        # Persist even a wrong-app screenshot locally, but never allow it as an action reference.
        self.device.assert_foreground(PACKAGE)
        self.meta['latest'] = {'name': name, 'created_epoch': time.time(), 'consumed': False,
                               'sha256': hashlib.sha256(screen.png).hexdigest()}
        self.save()
        self.event('observation', screenshot=name, width=screen.width, height=screen.height)
        return {'run': str(self.run), 'screenshot': str(self.run / name),
                'width': screen.width, 'height': screen.height,
                'mode': self.meta['mode'], 'last_input_outcome': self.meta.get('last_input_outcome')}

    def reference(self, path):
        return self.Screen.from_png(validate_reference(self.run, self.meta.get('latest', {}), path,
            min(120, self.settings.limits.max_observation_age_seconds)))

    def tap(self, args):
        self.remaining()
        if self.meta['inputs'] >= min(12, self.settings.limits.max_steps):
            raise ValueError('Supervised input limit reached')
        reference = self.reference(args.reference)
        left, top, right, bottom = args.bounds
        decision = self.Decision.model_validate({
            'move': {'action': 'tap', 'args': {'x': args.x, 'y': args.y}},
            'reason': args.note, 'observation': args.note, 'target': INTENTS[args.intent],
            'target_bounds': {'left': left, 'top': top, 'right': right, 'bottom': bottom},
            'confidence': 1.0, 'risks': [], 'completion_evidence': ''})
        # Confidence/risks reflect the supervisor's declaration, not a machine safety assessment.
        self.policy.validate(decision, reference)
        self.device.assert_foreground(PACKAGE)
        current = self.device.screenshot()
        before_name = 'before_' + uuid4().hex[:12] + '.png'
        (self.run / before_name).write_bytes(current.png)
        self.policy.validate(decision, current)
        difference = reference.target_difference(current, decision.target_bounds)
        self.event('supervisor_review', intent=args.intent, decision=decision.model_dump(),
                   screenshot=before_name, target_difference=difference,
                   reviewer='codex_visual_supervisor', remote_guard_used=False)
        if (reference.width, reference.height) != (current.width, current.height) or difference > self.settings.limits.pre_action_change_threshold:
            raise ValueError('Target or orientation changed; no input sent. Observe and inspect again')
        self.device.assert_foreground(PACKAGE)
        self.remaining()
        self.meta['latest']['consumed'] = True
        self.meta['inputs'] += 1
        self.meta['claim_attempted'] |= args.intent == 'claim-all'
        self.meta['last_input_outcome'] = 'unknown'
        self.save()  # Crash/timeout cannot make the same frame eligible for replay.
        self.event('action_requested', intent=args.intent, action=decision.move.model_dump())
        try:
            self.execute(self.device, decision.move)
        except BaseException:
            self.event('action_result', success=False, outcome='unknown', intent=args.intent)
            raise
        self.meta['last_input_outcome'] = 'runtime_returned'
        self.save()
        self.event('action_result', success=True, outcome='runtime_returned', intent=args.intent)
        self.device.wait(min(2, self.remaining()))
        return self.observe()

    def finish(self, args):
        self.reference(args.reference)
        if args.outcome == 'claimed' and not self.meta['claim_attempted']:
            raise ValueError('This session has not attempted claiming; use already-empty if appropriate')
        result = {'status': 'completed', 'outcome': args.outcome, 'mode': self.meta['mode'],
                  'unattended_agent_verified': False, 'completion_evidence': args.evidence,
                  'last_screenshot': self.meta['latest']['name'], 'input_attempts': self.meta['inputs'],
                  'verified_by': 'codex_visual_supervisor', 'log_dir': str(self.run)}
        self.event('supervisor_completion', **result)
        atomic_json(self.run / 'result.json', result)
        self.meta['status'] = 'completed'
        self.save()
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, default=DEFAULT_PROJECT)
    sub = parser.add_subparsers(dest='command', required=True)
    observe = sub.add_parser('observe', help='Capture a frame for Codex to inspect; never taps')
    observe.add_argument('--run', type=Path)
    tap = sub.add_parser('tap', help='One supervisor-reviewed tap; no model planning or input retries')
    tap.add_argument('--run', type=Path, required=True)
    tap.add_argument('--reference', type=Path, required=True)
    tap.add_argument('--intent', choices=INTENTS, required=True)
    tap.add_argument('--x', type=int, required=True)
    tap.add_argument('--y', type=int, required=True)
    tap.add_argument('--bounds', type=int, nargs=4, required=True, metavar=('LEFT', 'TOP', 'RIGHT', 'BOTTOM'))
    tap.add_argument('--note', required=True, help='Supervisor observations and why this exact target is safe')
    finish = sub.add_parser('finish', help='Record completion only after Codex verifies the latest frame')
    finish.add_argument('--run', type=Path, required=True)
    finish.add_argument('--reference', type=Path, required=True)
    finish.add_argument('--outcome', choices=['claimed', 'already-empty'], required=True)
    finish.add_argument('--evidence', required=True)
    args = parser.parse_args(argv)
    session = None
    try:
        session = Session(args.project, args.run)
        result = session.observe() if args.command == 'observe' else getattr(session, args.command)(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        # No environment variables or configuration content are printed.
        message = str(exc) if isinstance(exc, ValueError) and not hasattr(exc, 'errors') else type(exc).__name__
        if session is not None:
            session.event('supervised_step_stopped', reason=message)
        print(json.dumps({'status': 'stopped', 'reason': message}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
