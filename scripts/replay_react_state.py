"""Locally reproduce the recorded stale-effect failure and its bounded recovery.

No device/model calls. The corrected proposal is an explicit fixture, not a claim
that a real model produced it or that the game task completed.
"""
from __future__ import annotations
import argparse
from copy import deepcopy
import json
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[1]; sys.path[:0] = [str(ROOT_DIR / "src"), str(ROOT_DIR)]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trial-dir',type=Path,required=True)
    parser.add_argument('--output',type=Path,default=Path('data/development/react-state/recorded-recovery.json'))
    args=parser.parse_args()
    from core.planning import EffectAssessment, PlanProposal, effect_bound_schema
    from app_automation.apps.browndust2.autonomy import AutonomousRequest, AutonomousSession, AutonomousDecision
    from runtime.session import StateResyncRequired
    rows=[json.loads(s) for s in (args.trial_dir/'actions.jsonl').read_text().splitlines()]
    snapshot=next(e for e in rows if e['event']=='autonomous_progress' and e['step']==2)
    raw=next(e['raw'] for e in rows if e['event']=='api_reply' and e['phase']=='planner' and e['step']==3)
    session=AutonomousSession(AutonomousRequest.model_validate(snapshot['contract']))
    session.plan=PlanProposal.model_validate(snapshot['plan']);session.revisions=snapshot['plan_revisions']
    session.pending=deepcopy(snapshot['pending_action']);session.journal=deepcopy(snapshot['journal'])
    session.verified=deepcopy(snapshot['verified_subgoals'])
    session.attempted=deepcopy(snapshot.get('attempted',{}));session.observed=deepcopy(snapshot.get('observed',{}))
    session.spent=deepcopy(snapshot.get('spent',{}))
    before=session.context()
    try:
        effect_bound_schema(AutonomousDecision,None).model_validate_json(raw)
        scoped_rejection=False
    except ValueError:
        scoped_rejection=True
    candidate=AutonomousDecision.model_validate_json(raw)
    try:
        session.propose(candidate)
        resync=False
    except StateResyncRequired:
        resync=True
    assert scoped_rejection and resync and session.context()==before
    corrected=candidate.model_copy(update={'previous_effect':EffectAssessment(
        action_id=None,outcome='none',subgoal_complete=False,evidence='')})
    session.propose(corrected)
    assert session.journal==before['journal'] and session.pending is None
    assert session.attempted==before['attempted'] and session.spent==before['spent']
    report=dict(source_run=str(args.trial_dir.resolve()),device_used=False,remote_model_used=False,
        current_contract_rejects_stale_effect=scoped_rejection,host_requests_resync=resync,
        invalid_reply_does_not_change_host_state=True,corrected_fixture_accepted=True,
        historical_inputs_preserved=True,resource_budgets_preserved=True,
        new_device_inputs=0,task_completed=False,
        limitation='Corrected proposal is a local fixture; no claim of new model or real-device success.')
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0


if __name__=='__main__':raise SystemExit(main())
