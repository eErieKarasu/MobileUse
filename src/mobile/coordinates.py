"""Explicit coordinate conversion; never guess a model's coordinate convention."""
from core.schemas import Decision
from perception.screenshot import Screenshot


def convert_coordinates(decision: Decision, screen: Screenshot, *, to_pixels: bool) -> Decision:
    def transform(value, extent, axis):
        if to_pixels:
            if not 0 <= value <= 1000:
                raise ValueError("Normalized coordinates must be within 0..1000")
            return round(value * (extent - 1) / 1000)
        if not 0 <= value < extent:
            raise ValueError("Pixel coordinate outside screenshot")
        return round(value * 1000 / max(1, extent - 1))
    return _map_pixels(decision, screen, transform)


def rescale_pixels(decision, source, screen):
    """Map inclusive video coordinates onto the Android display without double rounding."""
    def transform(value, extent, axis):
        original = source.width if axis == "x" else source.height
        if not 0 <= value < original or original < 2:
            raise ValueError("Pixel coordinate outside video frame")
        return round(value * (extent - 1) / (original - 1))
    return _map_pixels(decision, screen, transform)


def _map_pixels(decision, screen, transform):
    if decision.target_bounds is None and decision.move.action not in {"tap", "swipe"}:
        return decision
    data = decision.model_dump()
    args = data["move"]["args"]
    for values in (args, data.get("target_bounds") or {}):
        for key, extent in (("x", screen.width), ("x1", screen.width), ("x2", screen.width),
                            ("left", screen.width), ("right", screen.width),
                            ("y", screen.height), ("y1", screen.height), ("y2", screen.height),
                            ("top", screen.height), ("bottom", screen.height)):
            if key not in values:
                continue
            axis = "x" if key in {"x", "x1", "x2", "left", "right"} else "y"
            values[key] = transform(values[key], extent, axis)
    return type(decision).model_validate(data)
