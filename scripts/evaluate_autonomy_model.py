"""Bounded real-model evaluation on synthetic screens; never constructs ADB.

Default: two-request initial-plan dry run. --simulate-input: at most six turns,
changing only the in-memory toy UI. Neither mode establishes device readiness.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[1]; sys.path[:0] = [str(ROOT_DIR / "src"), str(ROOT_DIR)]


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--live-model',action='store_true',required=True)
    parser.add_argument('--config',type=Path,default=Path('config.local.yaml'))
    parser.add_argument('--output-dir',type=Path,default=Path('data/examples/autonomy-model'))
    parser.add_argument('--simulate-input',action='store_true',help='Execute at most six turns in the in-memory synthetic UI only')
    args=parser.parse_args()
    from dotenv import load_dotenv
    from models.remote import RemoteVisionModel
    from examples.autonomous_ui import SyntheticUI
    from app_automation.config import load_game
    from core.settings import load_settings,Limits,ModelSettings
    from app_automation.apps.browndust2.autonomy import AutonomousRequest
    from tasks.runner import run_tasks
    root=Path(__file__).resolve().parents[1]
    settings=load_settings(args.config)
    config=ModelSettings.model_validate({**settings.model.model_dump(),
        'timeout_seconds':75.0,'max_completion_tokens':4000})
    settings=settings.model_copy(update={'model':config,'limits':Limits(max_steps=6 if args.simulate_input else 1,
        max_seconds=600 if args.simulate_input else 180,
        api_attempts=1,max_observation_age_seconds=170,settle_seconds=0,retry_delay_seconds=0)})
    load_dotenv(args.config.resolve().parent/'.env',override=False,interpolate=False)
    model=RemoteVisionModel(config)
    ui=SyntheticUI(seed=93)
    request=AutonomousRequest(goal=ui.goal,allow_free_gacha=True)
    try:
        result=run_tasks(ui,model,model,settings,load_game(root/'games','browndust2'),'browndust2',args.output_dir,
            project_root=root,autonomous_request=request,dry_run=not args.simulate_input)[0]
    finally:model.close()
    report={'device_used':False,'remote_model_used':True,'synthetic_input_executed':len(ui.actions),
        'unattended_device_verified':False,'task_completion_evaluated':args.simulate_input,
        'scope':'synthetic_task_only' if args.simulate_input else 'initial_plan_and_independent_review_only',
        'configured_model':config.name,'request_budget':12 if args.simulate_input else 2,
        'status':result['status'],'reason':result['reason'],
        'api_calls':result['api_calls'],'log_dir':result['log_dir'],'autonomy':result.get('autonomy')}
    output=Path(result['log_dir'])/'model-evaluation.json'
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({k:report[k] for k in ('status','reason','api_calls','synthetic_input_executed')},ensure_ascii=False,indent=2))
    print('Report: '+str(output.resolve()))
    return 0 if result['status']==('completed' if args.simulate_input else 'dry_run') else 1


if __name__=='__main__':raise SystemExit(main())
