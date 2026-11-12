"""Write isolated, replayable observations; predictions are never ground-truth labels."""
import json
from pathlib import Path
from uuid import uuid4

from PIL import ImageDraw

from perception.screenshot import Screenshot
from perception.types import DetectionResult


def save_observation(root: Path, screen: Screenshot, result: DetectionResult) -> Path:
    if (result.screenshot_fingerprint, result.width, result.height) != (screen.fingerprint, screen.width, screen.height):
        raise ValueError("Detection result belongs to a different screenshot")
    directory = root / uuid4().hex
    directory.mkdir(parents=True, exist_ok=False)
    (directory / "screenshot.png").write_bytes(screen.png)
    (directory / "predictions.json").write_text(result.model_dump_json(indent=2), encoding="utf-8")
    preview = screen.image()
    draw = ImageDraw.Draw(preview)
    for index, detection in enumerate(result.detections, 1):
        b = detection.bounds
        draw.rectangle((b.left, b.top, b.right - 1, b.bottom - 1), outline="lime", width=3)
        draw.text((b.left, max(0, b.top - 13)), f"#{index} {detection.score:.3f}", fill="lime")
    preview.save(directory / "annotated.png")
    (directory / "record.json").write_text(json.dumps({
        "schema_version": 1, "annotation_status": "unreviewed", "ground_truth": None,
        "screenshot_fingerprint": screen.fingerprint,
        "note": "Predictions are proposals, not training labels. Review before dataset export."
    }, indent=2), encoding="utf-8")
    return directory
