"""CLI entry for BrownDust2's offline local evidence evaluation."""
from pathlib import Path


def add_parser(commands, root: Path):
    parser = commands.add_parser("grounding-eval", help="Local OCR/control localization on historical PNGs")
    parser.add_argument("--dataset", type=Path, default=root / "data/replays/mail-facts/dataset.json")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", action="store_true", help="Use annotated semantic proposals, not model accuracy")
    mode.add_argument("--from-report", type=Path, help="Replay exact-image observations from a prior semantic report")
    parser.add_argument("--ocr-worker", type=Path, default=root / "tools/local-text-ocr")
    parser.add_argument("--references", type=Path,
                        default=root / "games/browndust2/resources/grounding/mail/references.json")
    parser.add_argument("--output-dir", type=Path, default=root / "data/replay-results/local-grounding")
    parser.add_argument("--local-seconds", type=float, default=15)


def run(args, root: Path):
    from app_automation.apps.browndust2.cli.grounding import run as run_game_command

    return run_game_command(args, root)
