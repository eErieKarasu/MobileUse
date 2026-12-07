"""Associate a verified close glyph with one foreground panel on the dimmed Y700 home."""
from dataclasses import dataclass

from perception.types import Box, Detection


_CLOSE_LABELS = {"login-close", "bonus-close", "notice-close"}
_SIGNATURE_GRID = 8
_COLOR_BYTES = _SIGNATURE_GRID ** 2 * 3
_EDGE_GRID = 12
_EDGE_MASK_BYTES = 2 * _EDGE_GRID * (_EDGE_GRID - 1) // 8
_SIGNATURE_BYTES = _COLOR_BYTES + 6 * _EDGE_MASK_BYTES


@dataclass(frozen=True)
class OwnedClose:
    panel: Box
    close: Detection
    signature: str


def _decode_panel_signature(signature: str | None) -> bytes:
    try:
        colors = bytes.fromhex(signature)
    except (TypeError, ValueError):
        return b""
    return colors if len(colors) in {_COLOR_BYTES, _SIGNATURE_BYTES} else b""


def same_panel_signature(first: str | None, second: str | None) -> bool:
    """Allow a small animated highlight while most of the panel stays still."""
    original = _decode_panel_signature(first)[:_COLOR_BYTES]
    current = _decode_panel_signature(second)[:_COLOR_BYTES]
    differences = [abs(a - b) for a, b in zip(original, current)]
    return bool(differences) and max(differences) <= 16 and sum(differences) <= 2 * len(differences)


def same_close_panel(before: Box, after: Box, first_signature: str | None, second_signature: str | None) -> bool:
    """The independently verified X must still belong to an overlapping, matching panel."""
    return before.iou(after) >= .94 and same_panel_signature(first_signature, second_signature)


def _edge_masks(signature: bytes) -> list[int]:
    return [int.from_bytes(signature[i:i + _EDGE_MASK_BYTES], "big")
            for i in range(_COLOR_BYTES, len(signature), _EDGE_MASK_BYTES)]


def different_panel_art(first: str | None, second: str | None) -> bool:
    """Require both widespread color changes and a change in the spatial pattern."""
    original, current = _decode_panel_signature(first), _decode_panel_signature(second)
    if len(original) != _SIGNATURE_BYTES or len(current) != _SIGNATURE_BYTES:
        return False
    differences = [abs(a - b) for a, b in zip(original[:_COLOR_BYTES], current[:_COLOR_BYTES])]
    changed = sum(sum(differences[i:i + 3]) >= 3 * 16 for i in range(0, len(differences), 3))
    cells = _SIGNATURE_GRID ** 2
    if changed < cells // 4 or sum(differences) < 10 * len(differences):
        return False
    # Compare the same physical locations entirely inside both contours.
    # Fades and tints preserve the local ordering of each color channel.
    before, after = _edge_masks(original), _edge_masks(current)
    reversed_edges = 0
    for channel in range(3):
        reversed_edges |= (before[channel] & after[channel + 3]) | (before[channel + 3] & after[channel])
    return reversed_edges.bit_count() >= 8


def _panel_edges(rgb, interior):
    import cv2
    import numpy as np

    grid = (_EDGE_GRID, _EDGE_GRID)
    colors = cv2.resize(rgb, grid, interpolation=cv2.INTER_AREA).astype(np.int16)
    owned = cv2.resize(interior, grid, interpolation=cv2.INTER_AREA) >= .999999
    differences = np.concatenate([np.diff(colors, axis=axis).reshape(-1, 3) for axis in (0, 1)])
    inside = np.concatenate(((owned[1:] & owned[:-1]).ravel(), (owned[:, 1:] & owned[:, :-1]).ravel()))
    # Store only six bitmasks: clear positive/negative edges per color channel.
    up = (differences >= 8) & inside[:, None]
    down = (differences <= -8) & inside[:, None]
    return np.packbits(np.stack((up.T, down.T)), axis=2).tobytes()


def panel_structure(image, bounds: Box) -> bytes:
    """Use a 12×12 screen-aligned grid, retaining edges only between cells fully inside the artwork bounds."""
    import numpy as np

    width, height = image.size
    interior = np.zeros((height // 8, width // 8), dtype=np.float32)
    interior[(bounds.top + 7) // 8:bounds.bottom // 8, (bounds.left + 7) // 8:bounds.right // 8] = 1
    return _panel_edges(np.asarray(image), interior)


def classify_panel_close(image, panel, detections, templates) -> tuple[Detection | None, bool]:
    """Return the owned X, plus whether any close glyph was seen anywhere."""
    # Shape proposes close glyphs anywhere, including outside the original
    # fixed ROIs. Both the outline and the calibrated color score are verified
    # on original pixels before exposing the panel's upper-right target.
    import cv2
    import numpy as np

    rgb = np.asarray(image)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)

    factor = 4
    reduced = cv2.resize(gray, None, fx=1 / factor, fy=1 / factor, interpolation=cv2.INTER_AREA)
    corner_left = panel.right - .15 * (panel.right - panel.left)
    corner_bottom = panel.top + .15 * (panel.bottom - panel.top)
    observed = [d.bounds for d in detections if d.label in _CLOSE_LABELS]
    candidates = []
    for spec, template in templates:
        if spec.label not in _CLOSE_LABELS:
            continue
        glyph = cv2.cvtColor(template, cv2.COLOR_RGB2GRAY)
        height, width = glyph.shape
        small = cv2.resize(glyph, None, fx=1 / factor, fy=1 / factor, interpolation=cv2.INTER_AREA)
        proposals = cv2.matchTemplate(reduced, small, cv2.TM_CCOEFF_NORMED)
        regions, _ = cv2.findContours((proposals >= .75).astype("uint8"), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for region in regions:
            x, y, w, h = cv2.boundingRect(region)
            left, top = max(0, (x - 1) * factor), max(0, (y - 1) * factor)
            rows = slice(top, (y + h) * factor + height)
            cols = slice(left, (x + w) * factor + width)
            shape = cv2.matchTemplate(gray[rows, cols], glyph, cv2.TM_CCOEFF_NORMED)
            _, score, _, (dx, dy) = cv2.minMaxLoc(shape)
            if score < .80:
                continue
            box = Box(left=left + dx, top=top + dy, right=left + dx + width, bottom=top + dy + height)
            observed.append(box)
            colors = 1 - cv2.matchTemplate(rgb[rows, cols], template, cv2.TM_SQDIFF_NORMED)
            _, score, _, (dx, dy) = cv2.minMaxLoc(np.where(shape >= .80, colors, -1.0))
            if score < spec.threshold:
                continue
            bounds = Box(left=left + dx, top=top + dy, right=left + dx + width, bottom=top + dy + height)
            if (corner_left <= bounds.left and bounds.right <= panel.right
                    and panel.top <= bounds.top and bounds.bottom <= corner_bottom):
                candidates.append(Detection(candidate_id=f"{spec.id}:{bounds.left}:{bounds.top}", label=spec.label,
                                            score=min(1.0, score), bounds=bounds, template_id=spec.id, scale=1.0))
    if not candidates:
        return None, bool(observed)
    close = max(candidates, key=lambda detection: detection.score)
    if any(box.iou(close.bounds) < .6 for box in observed):
        return None, True
    return close, True


def has_interior_panel(cv2, reduced, outer):
    # Look for a separate dialog boundary enclosing a substantial part of
    # the panel. Small calendar cells and the panel's own rim do not qualify.
    x, y, w, h = outer
    patch = reduced[y:y + h, x:x + w]
    edges = cv2.Canny(cv2.GaussianBlur(patch, (3, 3), 0), 20, 70)
    # A borderless dialog may interrupt a detailed poster without a closed
    # edge. Its broad, flat interior supplies another visible boundary.
    spread = cv2.morphologyEx(patch, cv2.MORPH_GRADIENT, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7)))
    flat = (spread < 9).astype("uint8")
    edge_contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    # Only positive flat regions count. Holes can be a picture on a flat
    # paper panel, and the flat paper itself fills almost the whole panel.
    flat_contours, _ = cv2.findContours(flat, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    flat_contours = [c for c in flat_contours
                     if not (cv2.boundingRect(c)[2] >= .93 * w and cv2.boundingRect(c)[3] >= .93 * h)]
    for contour in (*edge_contours, *flat_contours):
        left, top, width, height = cv2.boundingRect(contour)
        if (width < .40 * w or height < .10 * h or left < 2 or top < 2
                or left + width >= w - 2 or top + height >= h - 2):
            continue
        if cv2.contourArea(contour) < .88 * width * height:
            continue
        polygon = cv2.approxPolyDP(contour, .02 * cv2.arcLength(contour, True), True)
        if len(polygon) == 4 and cv2.isContourConvex(polygon):
            return True
    return False


def visible_panel(image) -> tuple[Box, str] | None:
    """Find one unobscured panel on the dimmed lobby and sample its artwork."""
    if image.size != (1904, 3040):
        return None

    import cv2
    import numpy as np

    rgb = np.asarray(image)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    # Extract the lit panel against the scrim at 1/8 scale, closing small
    # gaps through its artwork. This does not depend on the poster's content.
    factor = 8
    reduced = cv2.resize(gray, None, fx=1 / factor, fy=1 / factor, interpolation=cv2.INTER_AREA)
    mask = cv2.morphologyEx((reduced > 70).astype(np.uint8), cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    large = [c for c in contours if cv2.contourArea(c) >= .12 * reduced.size]
    if len(large) != 1:
        return None
    outer = cv2.boundingRect(large[0])
    x, y, w, h = outer
    if min(x, y, reduced.shape[1] - x - w, reduced.shape[0] - y - h) < 3 or cv2.contourArea(large[0]) < .70 * w * h:
        return None
    panel = Box(left=x * factor, top=y * factor, right=(x + w) * factor, bottom=(y + h) * factor)
    backdrop = np.ones(reduced.shape, dtype=bool)
    backdrop[y - 2:y + h + 2, x - 2:x + w + 2] = False
    if (reduced[backdrop] > 80).mean() > .02 or has_interior_panel(cv2, reduced, outer):
        return None

    # Keep the outer bound for ownership and backdrop hit testing. Thin art,
    # sparkles and lit HUD edges can join the contour for just one frame.
    # Sample colors from the panel body bounded by its majority-width rows
    # and majority-height columns so those fringes cannot shift the color grid.
    filled = np.zeros(reduced.shape, dtype=np.float32)
    cv2.drawContours(filled, large, -1, 1, cv2.FILLED)
    rows = np.flatnonzero(filled.sum(axis=1) >= w / 2)
    columns = np.flatnonzero(filled.sum(axis=0) >= h / 2)
    if not rows.size or not columns.size:
        return None
    patch = rgb[rows[0] * factor:(rows[-1] + 1) * factor, columns[0] * factor:(columns[-1] + 1) * factor]
    colors = cv2.resize(patch, (_SIGNATURE_GRID, _SIGNATURE_GRID), interpolation=cv2.INTER_AREA)
    return panel, (colors.tobytes() + _panel_edges(rgb, filled)).hex()


def identify_front_overlay(image, detections, templates) -> OwnedClose | None:
    """Associate a unique, template-verified X with the current visible panel."""
    panel = visible_panel(image)
    if panel is None:
        return None
    bounds, signature = panel
    close, _ = classify_panel_close(image, bounds, detections, templates)
    return OwnedClose(bounds, close, signature) if close else None
