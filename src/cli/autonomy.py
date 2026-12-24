"""CLI entry for BrownDust2's synthetic autonomous demo."""
from pathlib import Path


SCENARIOS=("success","already_done","recovery","paid","tickets","unknown_cost","no_effect","unknown_input","other_goal")


def add_parser(commands,root: Path):
    parser=commands.add_parser("autonomy-demo",help="Synthetic autonomous planner/guard contract replay; no .env/API/ADB")
    parser.add_argument("--scenario",choices=SCENARIOS,default="success")
    parser.add_argument("--logs-dir",type=Path,default=root/"data/examples/autonomy")
    parser.add_argument("--seed",type=int,default=17)


def run(args, root):
    from app_automation.apps.browndust2.cli.autonomy import run as run_game_command

    return run_game_command(args, root)
