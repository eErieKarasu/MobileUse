from datetime import datetime
from pathlib import Path
from uuid import uuid4
import json


def add_parser(commands, root: Path):
    parser = commands.add_parser("replay", help="Offline page/state replay; no .env, ADB or remote model")
    parser.add_argument("--dataset", type=Path, default=root / "data/replays/browndust2-mail/dataset.json")
    parser.add_argument("--output-dir", type=Path, default=root / "data/replay-results")
    parser.add_argument("--game", default="browndust2")
    parser.add_argument("--task", default="mail_reward")


def run(args, root: Path, registry=None) -> int:
    from app_automation.config import load_game
    from tasks.skills import prepare_tasks, prepare_workflow_factories
    from perception.replay import evaluate, save_report
    prepared = prepare_tasks(load_game(root / "games", args.game), args.game, args.task, root)
    factories = prepare_workflow_factories(prepared, root, registry)
    if len(factories) != 1:
        raise ValueError("Replay requires exactly one selected task")
    report = evaluate(args.dataset, factories[0])
    stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S") + "_" + uuid4().hex[:8]
    file = save_report(report, args.output_dir / stamp)
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    print("Report: " + str(file.resolve()))
    summary = report["summary"]
    return 0 if (summary["samples_correct"] == summary["samples_total"] and
                 summary["sequences_correct"] == summary["sequences_total"] and
                 summary["changes_correct"] == summary["changes_total"]) else 1
