"""Synthetic integration tests: no game screenshots, devices or API calls."""
import io
import json
import shutil
from pathlib import Path

import pytest
import yaml
from PIL import Image, ImageDraw

from agent.model import Reply
from demo import safe_guard
from games.base import load_game
from mobile.adb import DeviceError
from perception.pages import PageRecognizer
from perception.template_observer import TemplatePageObserver
from perception.screenshot import Screenshot
from settings import Limits, Settings
from tasks.mail import MailWorkflow, WorkflowViolation
from tasks.runner import run_tasks
from tasks.skills import PROJECT_ROOT


def screenshot(image):
    output = io.BytesIO()
    image.save(output, format="PNG")
    return Screenshot.from_png(output.getvalue())


def propose(workflow, screen):
    return workflow.propose(workflow.observer.observe(screen))


@pytest.fixture
def mail_fixture(tmp_path):
    pytest.importorskip("cv2")
    root = tmp_path / "project"
    assets = root / "assets/mail"
    assets.mkdir(parents=True)
    labels = {"home": "open_mail", "mail_available": "claim_all",
              "reward": "dismiss_reward", "mail_empty": "empty_evidence"}
    colors = [(30, 45, 65), (55, 30, 40), (20, 65, 40), (55, 55, 20)]
    screens, templates, pages = {}, [], []
    controls = {"home": (230, 120, 380, 180), "mail_available": (230, 510, 380, 570),
                "reward": (100, 350, 270, 410), "mail_empty": (100, 250, 280, 310)}
    for (page, label), color in zip(labels.items(), colors):
        boxes = [(20, 25, 155, 70), (210, 25, 360, 70), controls[page]]
        image = Image.new("RGB", (400, 600), color)
        draw = ImageDraw.Draw(image)
        names = [page + "_title", page + "_nav", label]
        for i, (name, box) in enumerate(zip(names, boxes)):
            draw.rectangle(box, fill=(60 + i * 50, 120, 100), outline="white", width=3)
            draw.text((box[0] + 6, box[1] + 10), name, fill="white")
        for name, box in zip(names, boxes):
            image.crop(box).save(assets / (name + ".png"))
            templates.append({"id": name, "label": name, "image": name + ".png", "threshold": 0.999,
                              "scales": [1.0], "roi": dict(zip(("left", "top", "right", "bottom"), box))})
        image.resize((200, 300)).save(assets / (page + ".png"))
        screens[page] = screenshot(image)
        pages.append({"page": page, "required": names, "reference": page + ".png",
                      "targets": [{"label": label, "anchor": label, "offsets": [0, 0, 0, 0]}]})
    (assets / "detector.yaml").write_text(json.dumps({"templates": templates}))
    manifest = assets / "pages.yaml"
    manifest.write_text(json.dumps({"width": 400, "height": 600, "detector": "detector.yaml", "pages": pages}))
    for skill in ("browndust2-mail-reward", "browndust2-start-game"):
        shutil.copytree(PROJECT_ROOT / "skills" / skill, root / "skills" / skill,
                        ignore=shutil.ignore_patterns("__pycache__"))
    binding = root / "skills/browndust2-mail-reward/runtime.yaml"
    data = yaml.safe_load(binding.read_text())
    data["workflow"]["perception"]["resource"] = "assets/mail/pages.yaml"
    binding.write_text(yaml.safe_dump(data, allow_unicode=True))
    game_dir = root / "games/browndust2"
    game_dir.mkdir(parents=True)
    shutil.copyfile(PROJECT_ROOT / "games/browndust2/config.yaml", game_dir / "config.yaml")
    lobby = Path("games/browndust2/resources/detectors/mail-lobby")
    shutil.copytree(PROJECT_ROOT / lobby, root / lobby)
    screens["unknown"] = screenshot(Image.new("RGB", (400, 600), "black"))
    return root, manifest, screens


def test_known_pages_and_modal_outside_anchors(mail_fixture):
    _, path, screens = mail_fixture
    recognizer = PageRecognizer(path)
    for page, screen in screens.items():
        assert recognizer.observe(screen).page == page
    image = screens["mail_available"].image()
    ImageDraw.Draw(image).rectangle((60, 180, 350, 450), fill="white")
    assert recognizer.observe(screenshot(image)).page == "unknown"
    assert recognizer.observe(screenshot(image.rotate(90, expand=True))).page == "unknown"


def test_claim_requires_observed_reward_then_empty(mail_fixture):
    _, path, screens = mail_fixture
    workflow = MailWorkflow(TemplatePageObserver(PageRecognizer(path)))
    actions = []
    for page in ("home", "mail_available", "reward", "mail_empty"):
        decision = propose(workflow, screens[page])
        actions.append(decision.move.action + ":" + workflow.planned_label)
        if decision.move.action == "finish":
            workflow.complete(workflow.observation)
        else:
            workflow.action_executed(decision)
    assert actions == ["tap:open_mail", "tap:claim_all", "tap:dismiss_reward", "finish:empty_evidence"]
    assert workflow.completion_outcome == "claimed"
    assert workflow.last_effect.status == "transition_verified"


@pytest.mark.parametrize("after", ["mail_empty", "home", "unknown"])
def test_missing_reward_or_wrong_transition_never_completes(mail_fixture, after):
    _, path, screens = mail_fixture
    workflow = MailWorkflow(TemplatePageObserver(PageRecognizer(path)))
    workflow.action_executed(propose(workflow, screens["mail_available"]))
    assert propose(workflow, screens[after]).move.action == "stop"
    assert workflow.last_effect.status == "unexpected"
    assert workflow.completion_outcome is None


def test_initial_empty_is_distinct_from_claimed_and_orphan_reward_stops(mail_fixture):
    _, path, screens = mail_fixture
    workflow = MailWorkflow(TemplatePageObserver(PageRecognizer(path)))
    assert propose(workflow, screens["reward"]).move.action == "stop"
    workflow = MailWorkflow(TemplatePageObserver(PageRecognizer(path)))
    assert propose(workflow, screens["mail_empty"]).move.action == "finish"
    workflow.complete(workflow.observation)
    assert workflow.completion_outcome == "already_empty" and not workflow.claim_attempted


def test_no_effect_waits_without_repeating_claim(mail_fixture):
    _, path, screens = mail_fixture
    workflow = MailWorkflow(TemplatePageObserver(PageRecognizer(path)))
    screen = screens["mail_available"]
    workflow.action_executed(propose(workflow, screen))
    assert [propose(workflow, screen).move.action for _ in range(3)] == ["wait", "wait", "stop"]
    assert workflow.last_effect.status == "no_effect"


def test_recheck_never_advances_progress_or_accepts_new_page(mail_fixture):
    _, path, screens = mail_fixture
    workflow = MailWorkflow(TemplatePageObserver(PageRecognizer(path)))
    decision = propose(workflow, screens["mail_available"])
    workflow.validate_candidate(workflow.observer.observe(screens["mail_available"]), decision)
    assert not workflow.claim_attempted and workflow.pending is None
    with pytest.raises(WorkflowViolation, match="page changed"):
        workflow.validate_candidate(workflow.observer.observe(screens["reward"]), decision)


class ReplayRuntime:
    def __init__(self, screens, pages):
        self.screens, self.pages, self.index, self.actions = screens, pages, 0, []

    def set_deadline(self, deadline):
        pass

    def screenshot(self):
        return Screenshot.from_png(self.screens[self.pages[self.index]].png)

    def assert_foreground(self, package):
        assert package == "com.neowizgames.game.browndust2"

    def tap(self, x, y):
        self.actions.append((x, y))
        self.index = min(self.index + 1, len(self.pages) - 1)

    def wait(self, seconds):
        pass


class GuardOnly:
    def __init__(self, **changes):
        self.changes, self.calls = changes, 0

    def decide(self, *args):
        pytest.fail("Confident local workflow invoked the remote planner")

    def review(self, screen, decision, context, timeout):
        self.calls += 1
        assert context["_task_skill"].instructions
        assert context["workflow"]["observation"]["scene_status"] == "known"
        return Reply(safe_guard(**self.changes).model_dump_json(), 0, {})


def run_local(mail_fixture, tmp_path, *, pages=None, guard=None, device=None, **kwargs):
    root, _, screens = mail_fixture
    device = device or ReplayRuntime(screens, pages or ["home", "mail_available", "reward", "mail_empty"])
    guard = guard or GuardOnly()
    settings = Settings(limits=Limits(settle_seconds=0, max_replans=0))
    result = run_tasks(device, guard, guard, settings, load_game(root / "games", "browndust2"),
                       "browndust2", tmp_path / "logs", project_root=root, local_workflow=True, **kwargs)[0]
    return result, device, guard


def test_local_runner_reviews_claim_and_rechecks_every_target(mail_fixture, tmp_path):
    result, device, guard = run_local(mail_fixture, tmp_path, task_id="邮箱物品领取")
    assert result["status"] == "completed" and len(device.actions) == 3
    assert result["workflow"]["completion_outcome"] == "claimed"
    assert result["api_calls"] == guard.calls == 1
    events = [json.loads(s) for s in (Path(result["log_dir"]) / "actions.jsonl").read_text().splitlines()]
    assert len([e for e in events if e["event"] == "screen_recheck"]) == 4
    assert any(e["effect"]["status"] == "transition_verified" for e in events if e.get("effect"))


def test_guard_rejection_and_unknown_pages_never_input(mail_fixture, tmp_path):
    result, device, guard = run_local(mail_fixture, tmp_path, pages=["mail_available"],
                                     guard=GuardOnly(allow=False, risks=["purchase"]))
    assert result["status"] == "stopped" and not device.actions and guard.calls == 1
    result, device, guard = run_local(mail_fixture, tmp_path, pages=["unknown"])
    assert result["status"] == "stopped" and not device.actions and guard.calls == 0


def test_dry_run_has_no_pending_input_or_claimed_completion(mail_fixture, tmp_path):
    result, device, guard = run_local(mail_fixture, tmp_path, dry_run=True)
    assert result["status"] == "dry_run" and not device.actions and guard.calls == 0
    assert result["workflow"]["completion_outcome"] is None
    assert result["workflow"]["pending_action"] is None


def test_page_changes_after_guard_do_not_dispatch(mail_fixture, tmp_path):
    _, _, screens = mail_fixture
    device = ReplayRuntime(screens, ["mail_available"])

    class ChangingGuard(GuardOnly):
        def review(self, *args):
            reply = super().review(*args)
            device.pages = ["unknown"]
            return reply

    result, _, _ = run_local(mail_fixture, tmp_path, device=device, guard=ChangingGuard())
    assert result["status"] == "stopped" and not device.actions


def test_unknown_input_outcome_does_not_replay_or_advance(mail_fixture, tmp_path):
    _, _, screens = mail_fixture

    class Failing(ReplayRuntime):
        def tap(self, x, y):
            self.actions.append((x, y))
            raise DeviceError("Synthetic input timeout")

    result, device, _ = run_local(mail_fixture, tmp_path, device=Failing(screens, ["mail_available"]))
    assert result["status"] == "stopped" and len(device.actions) == 1
    assert result["workflow"]["pending_action"] is None
    assert not result["workflow"]["claim_attempted"]
    assert result["workflow"]["unknown_input"]["node"] == "claim-mail"


@pytest.mark.parametrize("resource", ["assets/mail/pages.yaml", "games/browndust2/resources/detectors/mail-lobby/envelope.png"])
def test_missing_workflow_resource_fails_before_runtime(mail_fixture, tmp_path, resource):
    (mail_fixture[0] / resource).unlink()
    with pytest.raises(ValueError, match="page resource"):
        run_local(mail_fixture, tmp_path)
    assert not (tmp_path / "logs").exists()


@pytest.mark.parametrize("start,expected_remote", [("mail_empty", 0), ("mail_available", 1)])
def test_cli_defers_credentials_until_a_fixed_action_needs_review(mail_fixture, monkeypatch, start, expected_remote):
    import main

    root, _, screens = mail_fixture
    config = root / "config.yaml"
    config.write_text("{}")
    device = ReplayRuntime(screens, [start, "reward", "mail_empty"])
    remote_events = []

    class FakeAdb:
        def __init__(self, *args):
            pass

        def connect(self):
            pass

    class FakeRemote(GuardOnly):
        def __init__(self, config):
            assert remote_events == ["credentials"]
            remote_events.append("model")
            super().__init__()

        def close(self):
            assert self.calls == 1

    monkeypatch.setattr(main, "ROOT", root)
    monkeypatch.setattr(main, "ADB", FakeAdb)
    monkeypatch.setattr(main, "MobileRuntime", lambda adb: device)
    monkeypatch.setattr(main, "load_dotenv", lambda *args, **kwargs: remote_events.append("credentials"))
    monkeypatch.setattr(main, "RemoteVisionModel", FakeRemote)
    assert main.main(["--config", str(config), "run", "browndust2", "--local-workflow"]) == 0
    assert remote_events == (["credentials", "model"] if expected_remote else [])
