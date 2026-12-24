"""Explicit coordinate conversion; never guess a model's coordinate convention."""
from core.schemas import Decision
from perception.screenshot import Screenshot


def convert_coordinates(decision: Decision, screen: Screenshot, *, to_pixels: bool) -> Decision:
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
            value = values[key]
            if to_pixels:
                if not 0 <= value <= 1000:
                    raise ValueError("Normalized coordinates must be within 0..1000")
                values[key] = round(value * (extent - 1) / 1000)
            else:
                if not 0 <= value < extent:
                    raise ValueError("Pixel coordinate outside screenshot")
                values[key] = round(value * 1000 / max(1, extent - 1))
    return type(decision).model_validate(data)
