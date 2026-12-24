"""Reject historical misplaced proposals with real local OCR; never a model accuracy test."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[1]; sys.path[:0] = [str(ROOT_DIR / "src"), str(ROOT_DIR)]
from core.targeting import TargetLocation
from perception.screenshot import Screenshot
from perception.text import MacVisionTextBackend
from runtime.targeting import corroborate_text,TargetingError


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-dir',type=Path,required=True)
    parser.add_argument('--ocr-worker',type=Path,default=Path('tools/local-text-ocr'))
    parser.add_argument('--output',type=Path,default=Path('data/development/targeting-dashboard/recorded-targeting.json'))
    args=parser.parse_args()
    rows=[json.loads(s) for s in (args.run_dir/'actions.jsonl').read_text().splitlines()]
    ocr=MacVisionTextBackend(args.ocr_worker)
    report=[]
    for row in rows:
        if row['event']!='decision' or row['step'] not in (7,8,9,10):continue
        decision=row['decision'];screen=Screenshot.from_png((args.run_dir/row['screenshot']).read_bytes())
        text=ocr.recognize(screen,15)
        target=TargetLocation.model_validate(dict(status='located',candidates=[dict(name=decision['target'],
            role='button',bounds=decision['target_bounds'],enabled=True,occluded=False,
            evidence='Recorded proposal, not trusted target truth')],reason='Historical failed proposal')).candidates[0]
        rejected=False
        try:reason=corroborate_text(decision['target'],target,text)
        except TargetingError as exc:rejected=True;reason=str(exc)
        anchors=[s.model_dump() for s in text.spans if s.text and s.text in decision['target']]
        report.append(dict(step=row['step'],frame_fingerprint=screen.fingerprint,original_bounds=target.bounds.model_dump(),
            original_move=decision['move'],rejected=rejected,reason=reason,text_anchors=anchors))
    result=dict(mode='historical_proposals_real_local_ocr',model_requeried=False,device_inputs=0,
        model_accuracy_evaluated=False,samples=report,all_rejected=bool(report) and all(r['rejected'] for r in report))
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(dict(samples=len(report),all_rejected=result['all_rejected'],model_requeried=False,device_inputs=0)))
    return 0 if result['all_rejected'] else 1


if __name__=='__main__':raise SystemExit(main())
