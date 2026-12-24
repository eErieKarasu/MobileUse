"""Create a portable template bundle from an explicitly selected screenshot region."""
from pathlib import Path

from perception.screenshot import Screenshot
from perception.template import TemplateConfig, TemplateDetector, TemplateSpec
from perception.types import Box


def create_template(screen: Screenshot, bounds: Box, label: str, output: Path) -> Path:
    if not bounds.fits(screen.width, screen.height):
        raise ValueError("Template bounds are outside screenshot")
    if min(bounds.right - bounds.left, bounds.bottom - bounds.top) < 4:
        raise ValueError("Template must be at least 4 x 4 pixels")
    config = TemplateConfig(templates=[TemplateSpec(id="target", label=label, image="target.png")])
    image = screen.image().crop((bounds.left, bounds.top, bounds.right, bounds.bottom))
    from PIL import ImageStat
    if max(ImageStat.Stat(image).stddev) < 2:
        raise ValueError("Template needs visual detail; flat colors are ambiguous")
    output.mkdir(parents=True, exist_ok=False)
    image.save(output / "target.png")
    manifest = output / "detector.yaml"
    # JSON is a valid YAML subset and preserves scalar types exactly.
    manifest.write_text(config.model_dump_json(indent=2), encoding="utf-8")
    (output / "source.json").write_text(
        '{"screenshot_fingerprint": "' + screen.fingerprint + '", "bounds": ' + bounds.model_dump_json() + '}',
        encoding="utf-8")
    TemplateDetector(manifest)  # Validate the same bundle the detector will load.
    return manifest
