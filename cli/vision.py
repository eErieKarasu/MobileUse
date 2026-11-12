from pathlib import Path

from perception.screenshot import Screenshot
from perception.artifacts import save_observation
from perception.template import TemplateDetector
from perception.templates import create_template
from perception.types import Box


def add_parser(commands, root: Path):
    parser = commands.add_parser("detect", help="Offline local target detection; no ADB or model calls")
    parser.add_argument("--image", type=Path, required=True, help="Existing PNG screenshot")
    parser.add_argument("--manifest", type=Path, required=True, help="Template manifest YAML")
    parser.add_argument("--output-dir", type=Path, default=root / "data" / "observations")
    template = commands.add_parser("template", help="Create a template bundle from an existing screenshot")
    template.add_argument("--image", type=Path, required=True)
    template.add_argument("--box", nargs=4, type=int, required=True, metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"))
    template.add_argument("--label", required=True)
    template.add_argument("--output-dir", type=Path, required=True, help="New bundle directory; refuses overwrite")


def run(args) -> int:
    screen = Screenshot.from_png(args.image.read_bytes())
    if args.command == "template":
        bounds = Box(**dict(zip(("left", "top", "right", "bottom"), args.box)))
        manifest = create_template(screen, bounds, args.label, args.output_dir)
        print(f"Template manifest: {manifest.resolve()}")
        return 0
    result = TemplateDetector(args.manifest).detect(screen)
    directory = save_observation(args.output_dir, screen, result)
    print(result.model_dump_json(indent=2))
    print(f"Artifacts: {directory.resolve()}")
    return 0
