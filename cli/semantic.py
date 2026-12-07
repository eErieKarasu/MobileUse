"""CLI entry for BrownDust2's screenshot-only evaluation."""
from pathlib import Path


def add_parser(commands, root: Path):
    parser = commands.add_parser("semantic-eval", help="Screenshot fact evaluation; no device input")
    parser.add_argument("--dataset", type=Path, default=root / "data/replays/mail-facts/dataset.json")
    parser.add_argument("--output-dir", type=Path, default=root / "data/replay-results/mail-facts")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", action="store_true", help="Contract replay with annotated facts; no model accuracy claim")
    mode.add_argument("--live-model", action="store_true", help="Send selected historical PNGs to configured model")
    parser.add_argument("--sample", action="append", dest="samples")
    parser.add_argument("--max-calls", type=int, default=6)
    parser.add_argument("--max-seconds", type=float, default=240)
    parser.add_argument("--request-seconds", type=float, help="Explicit per-request timeout override, up to 120 seconds")
    parser.add_argument("--max-completion-tokens", type=int, default=4000)


def run(args, root: Path):
    from app_automation.apps.browndust2.cli.semantic import run as run_game_command

    return run_game_command(args, root)
