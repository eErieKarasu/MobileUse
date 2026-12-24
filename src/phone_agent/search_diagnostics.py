"""Local, linked image evidence for Android search-form reviews."""
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from PIL import ImageDraw, ImageFont

from perception.screenshot import Screenshot
from perception.text import padded_text_bounds
from perception.types import Box


ANDROID_COLOR = "#11875D"
VISION_COLOR = "#C02A79"
ENTRY_CANDIDATE_COLOR = "#0064BA"
ENTRY_DISPATCH_COLOR = "#CF4100"


def _owner_only(path, flags):
    return os.open(path, flags, 0o600)


def _write_bytes(path, data):
    with open(path, "xb", opener=_owner_only) as stream:
        stream.write(data)


def _overlay(screen, android_bounds, vision_bounds, kind, *, separate_sample, entry=False,
             candidate_point=None, dispatch_point=None):
    image = screen.image()
    draw = ImageDraw.Draw(image)
    width = max(2, min(image.size) // 360)
    if android_bounds:
        draw.rectangle(android_bounds, outline=ANDROID_COLOR, width=width)
    if vision_bounds:
        draw.rectangle(vision_bounds, outline=VISION_COLOR, width=width)

    android_label = "Android (separate sample)" if separate_sample else "Android input"
    if entry:
        android_label, visual_label = "Android entry", "Planner entry"
    else:
        visual_label = f"Vision {kind or 'box'}"
    labels = [(ANDROID_COLOR, android_label if android_bounds else android_label + " unavailable"),
              (VISION_COLOR, visual_label if vision_bounds else visual_label + " unavailable")]
    if candidate_point is not None:
        x, y = candidate_point
        radius = width * 4
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), outline=ENTRY_CANDIDATE_COLOR, width=width)
        labels.append((ENTRY_CANDIDATE_COLOR, "Proposed point"))
    if dispatch_point is not None:
        x, y = dispatch_point
        arm = width * 2
        draw.line((x - arm, y, x + arm, y), fill=ENTRY_DISPATCH_COLOR, width=width)
        draw.line((x, y - arm, x, y + arm), fill=ENTRY_DISPATCH_COLOR, width=width)
        labels.append((ENTRY_DISPATCH_COLOR, "Dispatched point"))

    # Keep the legend away from the targets while preserving the planner's original pixel axes.
    font = ImageFont.load_default(size=max(12, min(36, min(image.size) // 48)))
    padding = width + 2
    height = draw.textbbox((0, 0), "Ag", font=font, anchor="lt")[3] + padding * 2
    markers = [mark for mark in (android_bounds, vision_bounds, candidate_point, dispatch_point) if mark]
    at_bottom = all(mark[1] < image.height // 2 for mark in markers)
    top = image.height - height if at_bottom else 0
    left = 0
    for color, label in labels:
        item_width = draw.textlength(label, font=font) + 2 * padding
        if left and left + item_width > image.width:
            top += -height if at_bottom else height
            left = 0
        right = left + item_width
        draw.rectangle((left, top, right, top + height), fill=color)
        draw.text((left + padding, top + padding), label, font=font, fill="white", anchor="lt")
        left = right
    return image


def save_review_frames(root: Path, measurements: dict, *, screen: Screenshot, model_input: Screenshot | None,
                       crop_offset=(0, 0), crop_size=None, display_rotation=None,
                       review_screen: Screenshot | None = None, encode=None, planner_space=None, guard_space=None) -> dict:
    """Archive the actual model inputs and publish their relative manifest path in one rename."""
    now = datetime.now().astimezone()
    frame_id = f"screen_{now:%Y%m%dT%H%M%S}_{uuid4().hex}"
    frames = root / "phone-search" / "frames"
    if measurements.get("source") == "local_ocr":
        # Keep the field at original resolution, including the OCR margin. No whole-screen archive is needed.
        left, top, right, bottom = measurements["android_input_rect"]
        try:
            bounds = padded_text_bounds(screen, Box(left=left, top=top, right=right, bottom=bottom))
            image = screen.image().crop(bounds)
            frames.mkdir(mode=0o700, parents=True, exist_ok=True)
            with open(frames / f"{frame_id}.png", "xb", opener=_owner_only) as out:
                image.save(out, format="PNG")
        except (OSError, ValueError):
            return {"frame_archive_status": "write_failed"}
        return {"field_crop": f"frames/{frame_id}.png", "crop_bounds": list(bounds)}
    kind = measurements.get("vision_rect_kind")
    android_bounds = measurements.get("android_input_rect")
    vision_bounds = measurements.get("vision_text_rect") if kind == "text" else measurements.get("vision_editor_rect")
    entry = measurements["stage"] == "SEARCH_ENTRY"
    candidate_point = dispatch_point = None
    if entry:
        kind = "entry"
        android_bounds = measurements.get("android_entry_rect", android_bounds)
        vision_bounds = measurements.get("vision_entry_rect")
        candidate_point = measurements.get("candidate_point")
        if measurements.get("review_outcome") == "dispatched":
            dispatch_point = measurements.get("dispatch_point")
    def payload(frame, space):
        return encode(space, frame) if encode else (frame.png, "png", frame.width, frame.height)

    data, kind_name, w, h = payload(model_input, planner_space if entry else guard_space)
    same_png = screen.png == data
    model_file = "model-input." + kind_name
    separate_sample = measurements.get("source") == "independent_native_binding"
    if crop_size is None and screen.png == model_input.png:
        crop_size = (screen.width, screen.height)
    manifest = {
        "frame_id": frame_id, "recorded_at": now.isoformat(), "stage": measurements["stage"],
        "review_outcome": measurements.get("review_outcome"),
        "source": measurements.get("source"), "source_review_frame_id": measurements.get("source_review_frame_id"),
        "screenshot_to_binding_ms": measurements.get("screenshot_to_binding_ms"),
        "screen_captured_at_monotonic": screen.captured_at,
        "ui_tree_to_screenshot_ms": measurements.get("ui_tree_to_screenshot_ms"),
        "editor_candidate_region": measurements.get("editor_candidate_region"),
        "screenshot_size": [screen.width, screen.height], "model_input_size": [w, h],
        "crop_offset": list(crop_offset), "crop_size": crop_size, "display_rotation": display_rotation,
        "client_resize_scale_xy": [w / crop_size[0], h / crop_size[1]] if crop_size else None,
        "display_rotation_unit": "Android Surface rotation (quarter turns)",
        "model_input_source": f"{kind_name.upper()} supplied to guard.review and encoded in the client image payload",
        "provider_internal_preprocessing": "unobserved",
        "screenshot_sha256": sha256(screen.png).hexdigest(), "model_input_sha256": sha256(data).hexdigest(),
        "screen_coordinate_space": "original_pixel_xyxy_inclusive", "reported_space": measurements.get("reported_space"),
        "normalized_1000_to_input_pixel": "round(axis_value * (input_axis_size - 1) / 1000)",
        "android_bounds_source": ("separate Android UI hierarchy sample; acquisition time unobserved"
                                  if separate_sample else "Android UI hierarchy read for the review frame"),
        "android_bounds": android_bounds, "vision_rect_kind": kind,
        "vision_raw_bounds": measurements.get("reported_rect"), "vision_mapped_bounds": vision_bounds,
        "coverage": measurements.get("coverage"), "failure_reason": measurements.get("failure_reason"),
        "files": {"screenshot": "screen.png", "model_input": model_file, "overlay": "overlay.png"},
        "overlay_colors": {"android": ANDROID_COLOR, "vision": VISION_COLOR},
    }
    if "native_focus_evidence" in measurements:
        manifest["native_focus_evidence"] = measurements["native_focus_evidence"]
    if entry:
        manifest.update(
            model_input_source=f"{kind_name.upper()} supplied to the search entry planner",
            review_input_source="PNG supplied to the search entry verifier" if review_screen is not None else None,
            android_bounds_source="separate Android search entry observation" if android_bounds else None,
            reported_point=measurements.get("reported_point"), candidate_point=candidate_point, dispatch_point=dispatch_point,
            review_candidate_point=measurements.get("review_candidate_point") if review_screen is not None else None,
            vision_entry_rect=vision_bounds, android_entry_rect=android_bounds,
            entry_candidate_region=measurements.get("entry_candidate_region"),
            window_evidence=measurements.get("window_evidence"), system_bar_bounds=measurements.get("system_bar_bounds"),
            overlay_frame="screen.png (planner frame)", review_size=None, review_sha256=None,
            review_captured_at_monotonic=None,
        )
        manifest["overlay_colors"].update(candidate=ENTRY_CANDIDATE_COLOR, dispatch=ENTRY_DISPATCH_COLOR)
        if review_screen is not None and "android_selection" in measurements:
            manifest.update(review_input_source="PNG measured locally for the search entry",
                            local_entry_rect=measurements.get("local_entry_rect"))
        if review_screen is not None:
            if "android_selection" in measurements:
                review_data, fmt, rw, rh = review_screen.png, "png", review_screen.width, review_screen.height
            else:
                review_data, fmt, rw, rh = payload(review_screen, guard_space)
                manifest["review_input_source"] = f"{fmt.upper()} supplied to the search entry verifier"
            manifest.update(review_size=[rw, rh],
                            review_sha256=sha256(review_data).hexdigest(),
                            review_captured_at_monotonic=review_screen.captured_at)
            manifest["files"]["review"] = "review." + fmt
    # Publish a directory in one rename. The JSONL recorder links it only after all files exist.
    try:
        frames.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(dir=frames, prefix=".capture-") as staging:
            directory = Path(staging)
            _write_bytes(directory / "screen.png", screen.png)
            if same_png:
                try:
                    os.link(directory / "screen.png", directory / model_file)
                except OSError:
                    _write_bytes(directory / model_file, data)
            else:
                _write_bytes(directory / model_file, data)
            if entry and review_screen is not None:
                _write_bytes(directory / manifest["files"]["review"], review_data)
            overlay = _overlay(screen, android_bounds, vision_bounds, kind, separate_sample=separate_sample,
                               entry=entry, candidate_point=candidate_point, dispatch_point=dispatch_point)
            with open(directory / "overlay.png", "xb", opener=_owner_only) as stream:
                overlay.save(stream, format="PNG")
            _write_bytes(directory / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode())
            directory.rename(frames / frame_id)
    except (OSError, ValueError):
        return {"frame_archive_status": "write_failed"}
    return {"frame_id": frame_id, "frame_manifest": f"frames/{frame_id}/manifest.json"}
