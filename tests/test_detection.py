import io
import json

import pytest
from PIL import Image, ImageDraw

from perception.screenshot import Screenshot
from perception.types import Box


def screen(image):
    data = io.BytesIO()
    image.save(data, format="PNG")
    return Screenshot.from_png(data.getvalue())


@pytest.fixture
def bundle(tmp_path):
    pytest.importorskip("cv2", reason='Install vision extras (`pip install -e ".[vision]"`) for perception tests')
    from perception.templates import create_template
    target = Image.new("RGB", (24, 16), (30, 80, 160))
    draw = ImageDraw.Draw(target)
    draw.rectangle((2, 2, 20, 12), outline="white", width=2)
    draw.line((3, 11, 17, 4), fill="red", width=3)
    source = Image.new("RGB", (160, 100), "#303030")
    source.paste(target, (30, 40))
    manifest = create_template(screen(source), Box(left=30, top=40, right=54, bottom=56),
                               "mail", tmp_path / "templates")
    return manifest, target, source


def configure(manifest, **fields):
    data = json.loads(manifest.read_text())
    data["templates"][0].update(fields)
    manifest.write_text(json.dumps(data))


def test_matches_two_targets_and_restores_roi_coordinates(bundle):
    from perception.template import TemplateDetector
    manifest, target, source = bundle
    source.paste(target, (90, 60))
    configure(manifest, roi={"left": 20, "top": 30, "right": 140, "bottom": 90}, threshold=0.999)
    result = TemplateDetector(manifest).detect(screen(source))
    assert {(d.bounds.left, d.bounds.top) for d in result.detections} == {(30, 40), (90, 60)}
    assert result.screenshot_fingerprint == screen(source).fingerprint
    assert not result.truncated


def test_absent_and_occluded_targets_are_not_returned(bundle):
    from perception.template import TemplateDetector
    manifest, target, source = bundle
    detector = TemplateDetector(manifest)
    assert detector.detect(screen(Image.new("RGB", source.size, "black"))).detections == []
    ImageDraw.Draw(source).rectangle((30, 40, 50, 56), fill="black")
    assert detector.detect(screen(source)).detections == []


def test_scale_and_cross_template_nms(bundle):
    import cv2
    import numpy as np
    from perception.template import TemplateDetector
    manifest, target, source = bundle
    scaled = Image.fromarray(cv2.resize(np.array(target), (36, 24)))
    source = Image.new("RGB", (160, 100), "black")
    source.paste(scaled, (60, 50))
    configure(manifest, scales=[1.0, 1.5], threshold=0.999)
    data = json.loads(manifest.read_text())
    data["templates"].append({**data["templates"][0], "id": "variant"})
    manifest.write_text(json.dumps(data))
    result = TemplateDetector(manifest).detect(screen(source))
    assert len(result.detections) == 1
    assert result.detections[0].bounds == Box(left=60, top=50, right=96, bottom=74)
    assert result.detections[0].scale == 1.5


def test_fingerprints_and_ids_bind_to_frame_and_template(bundle):
    from perception.template import TemplateDetector
    manifest, target, source = bundle
    detector = TemplateDetector(manifest)
    first = detector.detect(screen(source))
    assert first.detections == detector.detect(screen(source)).detections
    source.putpixel((0, 0), (0, 1, 2))
    second = detector.detect(screen(source))
    assert first.detections[0].candidate_id != second.detections[0].candidate_id
    configure(manifest, threshold=0.99)
    assert detector.fingerprint != TemplateDetector(manifest).fingerprint


def test_invalid_manifest_roi_and_path_fail_closed(bundle):
    from perception.template import TemplateDetector
    manifest, _, source = bundle
    configure(manifest, roi={"left": 0, "top": 0, "right": 999, "bottom": 999})
    with pytest.raises(ValueError, match="ROI"):
        TemplateDetector(manifest).detect(screen(source))
    configure(manifest, image="../outside.png")
    with pytest.raises(ValueError, match="inside"):
        TemplateDetector(manifest)
    manifest.write_text("templates: [")
    with pytest.raises(ValueError, match="YAML"):
        TemplateDetector(manifest)


def test_flat_and_outside_templates_rejected(tmp_path):
    from perception.templates import create_template
    sample = screen(Image.new("RGB", (20, 20), "white"))
    with pytest.raises(ValueError, match="detail"):
        create_template(sample, Box(left=0, top=0, right=10, bottom=10), "flat", tmp_path / "flat")
    with pytest.raises(ValueError, match="outside"):
        create_template(sample, Box(left=0, top=0, right=30, bottom=30), "bad", tmp_path / "bad")


def test_cli_offline_artifacts_and_no_config_access(bundle, tmp_path, monkeypatch):
    from cli import main
    from mobile.adb import ADB
    manifest, _, source = bundle
    def forbidden(*args, **kwargs):
        pytest.fail("Offline detector must not access ADB, configuration or .env")
    monkeypatch.setattr(ADB, "connect", forbidden)
    monkeypatch.setattr(main, "load_dotenv", forbidden)
    monkeypatch.setattr(main, "load_settings", forbidden)
    path = tmp_path / "screen.png"
    source.save(path)
    output = tmp_path / "observations"
    assert main.main(["--config", "missing.yaml", "detect", "--image", str(path),
                      "--manifest", str(manifest), "--output-dir", str(output)]) == 0
    record = next(output.iterdir())
    predictions = json.loads((record / "predictions.json").read_text())
    assert len(predictions["detections"]) == 1
    assert json.loads((record / "record.json").read_text())["ground_truth"] is None
    assert (record / "screenshot.png").read_bytes() == path.read_bytes()
    with Image.open(record / "annotated.png") as preview:
        assert preview.size == source.size


def test_truncation_is_explicit(bundle):
    from perception.template import TemplateDetector
    manifest, target, source = bundle
    source.paste(target, (90, 60))
    data = json.loads(manifest.read_text())
    data["max_detections"] = 1
    manifest.write_text(json.dumps(data))
    result = TemplateDetector(manifest).detect(screen(source))
    assert len(result.detections) == 1 and result.truncated


def test_mismatched_artifacts_rejected(bundle, tmp_path):
    from perception.artifacts import save_observation
    from perception.template import TemplateDetector
    manifest, _, source = bundle
    result = TemplateDetector(manifest).detect(screen(source))
    source.putpixel((0, 0), (1, 2, 3))
    with pytest.raises(ValueError, match="different screenshot"):
        save_observation(tmp_path / "output", screen(source), result)
