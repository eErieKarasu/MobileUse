"""No-device autonomous contract demonstration using a synthetic UI."""
import json


def run(args,root):
    from examples.autonomous_ui import SyntheticUI,ScriptedPlanningModel,ScriptedIndependentGuard
    from app_automation.config import load_game
    from core.settings import Settings,Limits
    from app_automation.apps.browndust2.autonomy import AutonomousRequest
    from tasks.runner import run_tasks
    ui=SyntheticUI(args.scenario,seed=args.seed)
    model,guard=ScriptedPlanningModel(ui),ScriptedIndependentGuard(ui)
    request=AutonomousRequest(goal=ui.goal,allow_free_gacha=args.scenario!="other_goal")
    result=run_tasks(ui,model,guard,Settings(limits=Limits(settle_seconds=0,retry_delay_seconds=0)),
        load_game(root/"apps","browndust2"),"browndust2",args.logs_dir,project_root=root,
        autonomous_request=request)[0]
    print(json.dumps({"scenario":args.scenario,"status":result['status'],"reason":result['reason'],
        "scripted_planner":True,"scripted_guard":True,"remote_model_used":False,"device_used":False,
        "unattended_device_verified":False,"free_draws_attempted":result['autonomy']['free_draws_attempted'],
        "free_draws_observed":result['autonomy']['free_draws_observed']},ensure_ascii=False,indent=2))
    expected="completed" if args.scenario in {"success","already_done","recovery","other_goal"} else "stopped"
    return 0 if result['status']==expected else 1
