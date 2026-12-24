import hashlib
import json

import pytest

from cli import main
from perception.pages import PageRecognizer
from perception.template_observer import TemplatePageObserver
from app_automation.apps.browndust2.mail import MailWorkflow
from perception.replay import evaluate
from test_mail_workflow import mail_fixture


def workflow_factory(fixture):
    observer = TemplatePageObserver(PageRecognizer(fixture[1]))
    return lambda: MailWorkflow(observer)


def dataset(mail_fixture):
    root, _, screens = mail_fixture
    directory = root / "replay"
    directory.mkdir()
    samples = []
    for name in ("home", "mail_available", "reward", "mail_empty", "unknown"):
        data = screens[name].png
        (directory / (name + ".png")).write_bytes(data)
        samples.append({"id": name, "image": name + ".png", "sha256": hashlib.sha256(data).hexdigest(),
            "split": "adversarial" if name == "unknown" else "calibration", "page": name,
            "targets": [], "provenance": "synthetic_perturbation", "source": "synthetic test",
            "annotation_status": "reviewed", "reviewer": "test-fixture", "note": "Not real game evidence"})
    path = directory / "dataset.json"
    path.write_text(json.dumps({"version": 1, "name": "synthetic", "samples": samples, "notes": "Synthetic",
        "sequences": [{"id": "success", "frames": ["home", "mail_available", "reward", "mail_empty"],
                       "actions": ["tap:open_mail", "tap:claim_all", "tap:dismiss_reward", "finish:empty_evidence"],
                       "outcome": "claimed"}]}))
    return path


def test_replay_reports_provenance_and_no_live_verification(mail_fixture):
    report = evaluate(dataset(mail_fixture), workflow_factory(mail_fixture))
    assert report["summary"]["samples_correct"] == 5
    assert report["summary"]["sequences_correct"] == 1
    assert not report["device_used"] and not report["remote_model_used"]
    assert not report["unattended_device_verified"]


@pytest.mark.parametrize("fault", ["fingerprint", "external", "unreviewed", "missing-frame"])
def test_replay_refuses_tampered_unreviewed_and_external_data(mail_fixture, fault):
    path = dataset(mail_fixture)
    data = json.loads(path.read_text())
    if fault == "fingerprint":
        (path.parent / "home.png").write_bytes(b"changed")
    elif fault == "external":
        data["samples"][0]["image"] = "../../outside.png"
    elif fault == "unreviewed":
        data["samples"][0]["annotation_status"] = "unreviewed"
    else:
        data["sequences"][0]["frames"][0] = "absent"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        evaluate(path, workflow_factory(mail_fixture))


def test_cli_replay_never_loads_env_settings_adb_or_model(mail_fixture, monkeypatch, capsys):
    path = dataset(mail_fixture)
    monkeypatch.setattr(main, "ROOT", mail_fixture[0])

    def forbidden(*args, **kwargs):
        pytest.fail("Offline replay touched a runtime dependency")

    for name in ("load_dotenv", "load_settings", "ADB", "RemoteVisionModel"):
        monkeypatch.setattr(main, name, forbidden)
    assert main.main(["--config", "/absent/config.yaml", "replay", "--dataset", str(path)]) == 0
    assert "Report:" in capsys.readouterr().out


@pytest.mark.parametrize("score", [0.99, 0.2])
def test_maa_adapter_uses_inverted_score_and_exclusive_boxes(monkeypatch, score):
    """Regression for method=1 accidentally accepting low-quality raw distances."""
    pytest.importorskip("numpy")
    import importlib.util
    import sys
    from types import ModuleType, SimpleNamespace
    from cli.demo import make_screen
    from perception.template import TemplateConfig, TemplateSpec
    from tasks.skills import PROJECT_ROOT
    spec = importlib.util.spec_from_file_location("mail_backend_eval", PROJECT_ROOT / "scripts/evaluate_mail_backend.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    pipeline = ModuleType("maa.pipeline")
    pipeline.JRecognitionType = SimpleNamespace(TemplateMatch="TemplateMatch")
    pipeline.JTemplateMatch = lambda **kwargs: SimpleNamespace(**kwargs)
    parent = ModuleType("maa")
    parent.__path__ = []
    monkeypatch.setitem(sys.modules, "maa", parent)
    monkeypatch.setitem(sys.modules, "maa.pipeline", pipeline)
    calls = []
    recognition = SimpleNamespace(hit=True, best_result=SimpleNamespace(box=[10, 20, 30, 40], score=score))
    detail = SimpleNamespace(nodes=[SimpleNamespace(recognition=recognition)])

    class Tasker:
        def post_recognition(self, kind, params, image):
            calls.append(params)
            return SimpleNamespace(wait=lambda: SimpleNamespace(get=lambda: detail))

    detector = module.MaaDetector.__new__(module.MaaDetector)
    detector.tasker = Tasker()
    detector.fingerprint = "test-only"
    detector.config = TemplateConfig(templates=[TemplateSpec(id="one", label="button", image="test.png", threshold=0.97)])
    if score < 0.97:
        with pytest.raises(ValueError, match="higher-is-better"):
            detector.detect(make_screen(0))
    else:
        result = detector.detect(make_screen(0))
        box = result.detections[0].bounds
        assert (box.left, box.top, box.right, box.bottom) == (10, 20, 40, 60)
    assert calls[0].method == 10001
