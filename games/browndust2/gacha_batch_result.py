"""Live portrait batch-result card-frame recognition, independent of card art."""
from functools import lru_cache
from pathlib import Path

from perception.types import Box


@lru_cache(maxsize=1)
def _lattice():
    import cv2
    path = Path(__file__).parent / "resources/gacha/batch-card-lattice.png"
    template = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if template is None:
        raise ValueError("Missing local BrownDust2 batch-result frame template")
    return template


def result_cards(image):
    """Count distinct white lattice footers with bounded NMS and a high score."""
    import cv2
    import numpy as np
    gray = np.asarray(image.convert("L"))
    template = _lattice()
    left, top = 100, 850
    scores = cv2.matchTemplate(gray[top:2000, left:1800], template, cv2.TM_CCOEFF_NORMED)
    found = []
    while len(found) <= 10:
        _, score, _, (x, y) = cv2.minMaxLoc(scores)
        if score < .92:
            break
        found.append((Box(left=x+left, top=y+top, right=x+left+template.shape[1],
                          bottom=y+top+template.shape[0]), score))
        scores[max(0, y-90):y+91, max(0, x-130):x+131] = -1
    return found if 1 <= len(found) <= 10 else []
