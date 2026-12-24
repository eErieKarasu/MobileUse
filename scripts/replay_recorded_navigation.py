"""Local replay of an annotated historical navigation triple. No network/device.

Reuses recorded planner/guard judgments as test doubles; it does not test a model's
ability to recognize the screenshots or prove unattended device success.
"""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[1]; sys.path[:0] = [str(ROOT_DIR / "src"), str(ROOT_DIR)]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trial-dir',type=Path,required=True)
    parser.add_argument('--output-dir',type=Path,default=Path('data/development/architecture/recorded-local'))
    args=parser.parse_args()
    from app_automation.config import load_game
    from app_automation.apps.browndust2.autonomy import AutonomousRequest, AutonomousDecision, AutonomousGuard
    from models.base import Reply
    from perception.screenshot import Screenshot
    from core.settings import Limits, Settings
    from tasks.runner import run_tasks
    root=Path(__file__).resolve().parents[1]
    events=[json.loads(s) for s in (args.trial_dir/'actions.jsonl').read_text().splitlines()]
    candidate=next(e['decision'] for e in events if e['event']=='decision')
    verdict=next(e['verdict'] for e in events if e['event']=='guard')
    candidate['cost']['scope_id']=None
    verdict['cost']['scope_id']=None;verdict['coverage']=None
    turn=AutonomousDecision.model_validate(candidate)
    guard=AutonomousGuard.model_validate(verdict)
    paths=[args.trial_dir/n for n in ['step_001.png','step_001_review.png','step_001_verified.png']]
    images=[p.read_bytes() for p in paths]
    fingerprints={Screenshot.from_png(data).fingerprint for data in images}
    class Frames:
        index=0
        def set_deadline(self,deadline):pass
        def assert_foreground(self,package):
            assert package=='com.neowizgames.game.browndust2'
        def screenshot(self):
            data=images[min(self.index,2)];self.index+=1
            return Screenshot.from_png(data)
        def wait(self,seconds):pass
        def tap(self,*args):raise AssertionError('Local dry replay cannot dispatch input')
    class AnnotatedPlanner:
        def plan_task(self,screen,context,timeout):
            assert screen.fingerprint in fingerprints
            return Reply(turn.model_dump_json(),0,{})
    class AnnotatedGuard:
        def review(self,screen,decision,context,timeout):
            assert screen.fingerprint in fingerprints and decision==turn
            return Reply(guard.model_dump_json(),0,{})
    request=AutonomousRequest(goal='Replay the annotated historical navigation only',allow_free_gacha=True,max_free_draws=10)
    result=run_tasks(Frames(),AnnotatedPlanner(),AnnotatedGuard(),Settings(limits=Limits(max_steps=1,settle_seconds=0)),
        load_game(root/'games','browndust2'),'browndust2',args.output_dir,autonomous_request=request,dry_run=True)[0]
    current=[json.loads(s) for s in (Path(result['log_dir'])/'actions.jsonl').read_text().splitlines()]
    report=dict(status=result['status'],reason=result['reason'],device_used=False,remote_model_used=False,
        planner_backend='recorded_annotation',guard_backend='recorded_annotation',input_dispatched=False,
        unattended_device_verified=False,semantic_rechecks=sum(e['event']=='final_guard' for e in current),
        source_images=[dict(name=p.name,sha256=hashlib.sha256(data).hexdigest()) for p,data in zip(paths,images)],
        screen_rechecks=[e for e in current if e['event']=='screen_recheck'],log_dir=result['log_dir'])
    output=Path(result['log_dir'])/'local-replay.json'
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({k:report[k] for k in ['status','reason','semantic_rechecks']},ensure_ascii=False))
    print('Report: '+str(output.resolve()))
    return 0 if result['status']=='dry_run' and report['semantic_rechecks']==1 else 1


if __name__=='__main__':raise SystemExit(main())
