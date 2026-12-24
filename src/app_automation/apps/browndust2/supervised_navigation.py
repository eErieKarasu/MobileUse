"""Optional OCR evidence for one explicitly supervised, cost-free navigation label.

No extraction of motion pixels: the whole visible label must remain readable in
three frames. This exception never applies to reward/draw/price buttons.
"""
from dataclasses import dataclass
from pathlib import Path
import json
import subprocess

from core.paths import PROJECT_ROOT
from core.schemas import TargetBounds
from perception.screenshot import Screenshot


@dataclass(frozen=True)
class NavigationEvidence:
    label: str
    fingerprints: tuple[str, ...]
    bounds: tuple[int, int, int, int]
    boxes: tuple[tuple[float, ...], ...]

    def matches(self, frames, bounds, target) -> bool:
        return (self.label == target == '抽抽乐' and self.fingerprints == tuple(s.fingerprint for s in frames)
                and self.bounds == (bounds.left, bounds.top, bounds.right, bounds.bottom))


def validate_label_rows(rows: list, expected: str, bounds: TargetBounds) -> tuple:
    if expected != '抽抽乐' or not 3 <= len(rows) <= 8:
        raise ValueError('Only the supervised draw-list navigation label is supported')
    boxes = []
    for result in rows:
        items = result['rows']
        if len(items) != 1 or items[0]['text'] != expected or items[0]['confidence'] < 0.95:
            raise ValueError('Navigation label is missing, ambiguous, or changed')
        box = tuple(float(v) for v in items[0]['box'])
        if len(box) != 4 or not (bounds.left - 0.01 <= box[0] < box[2] <= bounds.right + 1
                                and bounds.top - 0.01 <= box[1] < box[3] <= bounds.bottom + 1):
            raise ValueError('Navigation label outside the full target')
        boxes.append(box)
    if any(abs(a-b) > 2 for box in boxes[1:] for a,b in zip(boxes[0], box)):
        raise ValueError('Navigation label moved')
    return tuple(boxes)


def read_navigation_evidence(paths: list[Path], frames: list[Screenshot], bounds: TargetBounds,
                             expected: str, timeout: float) -> NavigationEvidence:
    executable = PROJECT_ROOT / 'games' / 'tools' / 'read-label'
    if not executable.is_file():
        raise ValueError('Optional local OCR helper is unavailable; cannot exempt target pixels')
    # Ensure evidence comes from exactly the images supplied to the freshness gate.
    if not 3 <= len(paths) <= 8 or len(paths) != len(frames) or any(p.read_bytes() != s.png for p,s in zip(paths, frames)):
        raise ValueError('OCR frame mismatch')
    coordinates = (bounds.left, bounds.top, bounds.right, bounds.bottom)
    result = subprocess.run([str(executable), *map(str, coordinates), *map(str, paths)],
                            capture_output=True, check=True, timeout=timeout)
    rows = json.loads(result.stdout)
    boxes = validate_label_rows(rows, expected, bounds)
    return NavigationEvidence(expected, tuple(s.fingerprint for s in frames), coordinates, boxes)
