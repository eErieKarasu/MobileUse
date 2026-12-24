import hashlib
import json
from pathlib import Path

import pytest

from cli.demo import make_screen
from perception.semantic_eval import SemanticDataset, load_dataset


def dataset(tmp_path):
    png = make_screen(0).png
    (tmp_path / "image.png").write_bytes(png)
    sample = dict(id="one", image="image.png", sha256=hashlib.sha256(png).hexdigest(),
        session="s1", split="regression", source="synthetic:test", expected_scene="unknown",
        overlay_state="not_observed", facts=[])
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(dict(version=1, note="synthetic tests", annotation_scope="task_critical_facts",
                                   samples=[sample])))
    return path


@pytest.mark.parametrize("fault", ["session", "image", "pixels", "path", "hash"])
def test_dataset_rejects_leakage_tampering_and_external_paths(tmp_path, fault):
    path = dataset(tmp_path)
    data = json.loads(path.read_text())
    sample = data["samples"][0]
    if fault in {"session", "image", "pixels"}:
        other = {**sample, "id": "two", "split": "session_holdout"}
        if fault != "session": other["session"] = "s2"
        if fault in {"session", "pixels"}:
            from PIL import Image
            with Image.open(tmp_path / "image.png") as im: im.save(tmp_path / "other.png", compress_level=1)
            other.update(image="other.png", sha256=hashlib.sha256((tmp_path / "other.png").read_bytes()).hexdigest())
        data["samples"].append(other)
    elif fault == "path": sample["image"] = "../outside.png"
    else: sample["sha256"] = "0" * 64
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError): load_dataset(path)


def test_fixture_cli_never_loads_credentials_constructs_adb_or_claims_model_accuracy(tmp_path, monkeypatch):
    from cli import main
    import dotenv
    path = dataset(tmp_path)
    def forbidden(*args, **kwargs): raise AssertionError("Forbidden external setup")
    monkeypatch.setattr(main, "ADB", forbidden)
    monkeypatch.setattr(dotenv, "load_dotenv", forbidden)
    assert main.main(["--config", str(tmp_path / "missing.yaml"), "semantic-eval", "--fixture",
                      "--dataset", str(path), "--output-dir", str(tmp_path / "reports")]) == 0
    report = json.loads(next((tmp_path / "reports").glob("*/report.json")).read_text())
    assert not any(report[k] for k in ("remote_model_used", "device_used", "guard_evaluated",
                                      "unattended_device_verified", "fixture_results_are_model_accuracy"))


def test_local_evidence_cli_keeps_offline_boundary(tmp_path,monkeypatch):
    from cli import main
    import dotenv
    from perception.text import MacVisionTextBackend,TextResult
    from perception.observation import FrameInfo
    from perception.grounding import ReferenceLocator
    path=dataset(tmp_path)
    def forbidden(*args,**kwargs):raise AssertionError("External setup is forbidden")
    monkeypatch.setattr(main,"ADB",forbidden)
    monkeypatch.setattr(dotenv,"load_dotenv",forbidden)
    monkeypatch.setattr(MacVisionTextBackend,"__init__",lambda self,*args,**kwargs:None)
    monkeypatch.setattr(MacVisionTextBackend,"fingerprint","test-local",raising=False)
    monkeypatch.setattr(MacVisionTextBackend,"calls",0,raising=False)
    monkeypatch.setattr(MacVisionTextBackend,"cache_hits",0,raising=False)
    monkeypatch.setattr(MacVisionTextBackend,"recognize",lambda self,s,timeout:TextResult(
        frame=FrameInfo.from_screen(s),producer="test-local",spans=[],elapsed_ms=0))
    monkeypatch.setattr(ReferenceLocator,"__init__",lambda self,*args,**kwargs:None)
    monkeypatch.setattr(ReferenceLocator,"fingerprint","test-references",raising=False)
    monkeypatch.setattr(ReferenceLocator,"detect",lambda *args:None)
    assert main.main(["--config",str(tmp_path/"missing.yaml"),"grounding-eval","--fixture",
        "--dataset",str(path),"--output-dir",str(tmp_path/"local-reports")])==0
    report=json.loads(next((tmp_path/"local-reports").glob("*/report.json")).read_text())
    assert report['local_evidence_used'] and not report['model_requeried']
    assert not report['device_used'] and not report['remote_model_used']


def test_live_selection_fails_before_credentials_and_requests(tmp_path, monkeypatch):
    from cli import main
    import dotenv
    path = dataset(tmp_path)
    def forbidden(*args, **kwargs): raise AssertionError("Credential loading not expected")
    monkeypatch.setattr(dotenv, "load_dotenv", forbidden)
    assert main.main(["--config", str(tmp_path / "missing.yaml"), "semantic-eval", "--live-model",
                      "--dataset", str(path), "--sample", "unknown"]) == 2


def test_explicit_timeout_override_rejects_unbounded_requests_before_credentials(tmp_path, monkeypatch):
    from cli import main
    import dotenv
    path = dataset(tmp_path)
    def forbidden(*args, **kwargs): raise AssertionError("Credential loading not expected")
    monkeypatch.setattr(dotenv, "load_dotenv", forbidden)
    assert main.main(["--config", str(tmp_path / "missing.yaml"), "semantic-eval", "--live-model",
                      "--dataset", str(path), "--request-seconds", "121"]) == 2


def test_semantic_runtime_binding_is_lazy_and_exactly_game_bound(monkeypatch):
    from tasks.registry import default_registry
    from tasks.workflow import TaskIdentity, ObserverBinding, WorkflowBinding
    from core.settings import ModelSettings
    from app_automation.config import load_game
    from tasks.skills import prepare_tasks, prepare_workflow_factories
    from models.remote import RemoteVisionModel
    root = Path(__file__).resolve().parents[1]
    game = load_game(root / "apps", "browndust2")
    game.tasks[0].workflow = WorkflowBinding(
        id="browndust2-mail-facts-v1",
        perception=ObserverBinding(id="vision-facts-v1", parameters={"max_calls": 12, "max_seconds": 180.0, "request_seconds": 45.0}),
    )
    def forbidden(*args, **kwargs): raise AssertionError("Client must be lazy")
    monkeypatch.setattr(RemoteVisionModel, "__init__", forbidden)
    prepared = prepare_tasks(game, "browndust2", "mail_reward", root)
    configured = default_registry(ModelSettings(name="test"))
    workflow = prepare_workflow_factories(prepared, root, configured)[0]()
    assert workflow.id == "browndust2-mail-facts-v1" and workflow.observer.stats()["calls"] == 0
    with pytest.raises(ValueError, match="match"):
        configured.bind(TaskIdentity(game_id="other", package=game.game.package, task_id="mail_reward"),
                        prepared[0][1].workflow, root)
