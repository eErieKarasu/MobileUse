import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image

from cli import main
from app_automation.config import load_game
from app_automation.apps.browndust2.autonomy import AutonomousRequest
from app_automation.apps.browndust2.start_game import StartGameWorkflow
from app_automation.apps.browndust2.start_game_lobby import LOBBY, StartGameObserver
from mobile.device import MobileRuntime
from perception.screenshot import Screenshot
from runtime.runlog import LAUNCH_ID_ENV
from core.settings import Limits, Settings
from tasks.runner import run_tasks
from tasks.skills import PROJECT_ROOT, prepare_tasks
from tasks.workflow import WorkflowViolation
from test_browndust_batch_gacha import BatchUI, LifecycleUI, run as draw
from test_display import FakeADB
from test_observation import frame


def batch_goal():
    return AutonomousRequest(goal="抽取所有免费卡池", allow_free_gacha=True, max_free_draws=7)


def start(tmp_path, monkeypatch, ui, then=None, *, dry_run=False):
    monkeypatch.setattr("app_automation.apps.browndust2.gacha.RapidOcrTextBackend", lambda: ui)
    return run_tasks(ui, None, None, Settings(limits=Limits(settle_seconds=0)),
                     load_game(PROJECT_ROOT / "apps", "browndust2"), "browndust2",
                     tmp_path, task_id="开始游戏", then_request=then, dry_run=dry_run)


@pytest.mark.parametrize("with_draw", [False, True])
def test_standalone_start_and_ordered_batch_use_distinct_journals(tmp_path, monkeypatch, with_draw):
    identifier = str(uuid4())
    monkeypatch.setenv(LAUNCH_ID_ENV, identifier)
    ui = LifecycleUI()
    results = start(tmp_path, monkeypatch, ui, batch_goal() if with_draw else None)
    assert [row["task_id"] for row in results] == (["start_game", "autonomous_request"] if with_draw else ["start_game"])
    assert all(row["status"] == "completed" and row["api_calls"] == 0 for row in results), results
    journals = [[json.loads(line) for line in (Path(result["log_dir"]) / "actions.jsonl").read_text().splitlines()]
                for result in results]
    assert all(rows[0]["launch_id"] == identifier and rows[-1]["event"] == "task_end" for rows in journals)
    assert [event["workflow_node"] for event in journals[0] if event["event"] == "action_requested"] == [
        "startup_enter", "startup_home", "startup_close_move", "startup_close_casino",
        "startup_close_bonus", "startup_close_notice"]
    assert results[0]["workflow"]["node"] == "lobby_ready"
    assert results[0]["workflow"]["observation"]["scene_id"] == LOBBY
    assert len([op for op in ui.inputs if op[0] == "launch"]) == 1
    if with_draw:
        draw_inputs = [event["workflow_node"] for event in journals[1] if event["event"] == "action_requested"]
        assert draw_inputs[0] == "open_gacha"
        assert results[1]["autonomy"]["observed"] == {"free_gacha": 3}
    else:
        assert ui.phase == "home"
        assert not list((tmp_path / ".state").rglob("*-free-batch.json"))


class AlreadyOpenGame(LifecycleUI):
    def __init__(self, landing):
        super().__init__()
        self.landing = landing

    def launch_app(self, package):
        self.inputs.append(("launch", package))
        self.phase = self.landing


def test_start_game_relocates_replaced_popups_and_closes_successive_artwork(tmp_path, monkeypatch):
    from PIL import Image
    from test_browndust_overlay import EXPECTED_TAP, _png, overlay_frame
    from test_browndust_startup import make_screen

    activity, spans = overlay_frame()
    other = activity.image()
    artwork = (450, 660, 1440, 2360)
    other.paste(other.crop(artwork).transpose(Image.Transpose.FLIP_LEFT_RIGHT), artwork)
    panels = [(activity, spans), (Screenshot.from_png(_png(other)), spans), (activity, spans)]
    notice = make_screen("notice")  # The notice has its X at different coordinates.
    lobby = LifecycleUI()
    lobby.phase = "home"
    home = lobby.screenshot()

    class ChangingPopups(AlreadyOpenGame):
        def __init__(self):
            super().__init__("popups")
            self.index = 0
            # Each pair changes between planning and dispatch, before the stack settles.
            lobby_then_notice = ((home, lobby.text[home.fingerprint]), notice)
            switches = (notice, panels[0], panels[0], notice) * 2
            self.before_tap = iter(lobby_then_notice + switches)

        def screenshot(self):
            if self.phase != "popups":
                return super().screenshot()
            frame, labels = next(self.before_tap, panels[self.index])
            screen = Screenshot.from_png(frame.png)
            self.text[screen.fingerprint] = labels
            return screen

        def tap(self, x, y):
            assert self.phase == "popups" and (x, y) == EXPECTED_TAP
            self.inputs.append(("close", self.index))
            self.index += 1
            if self.index == len(panels):
                self.phase = "home"

    ui = ChangingPopups()
    result, = start(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    assert result["replans"] == 0
    assert result["workflow"]["visits"]["startup_close_overlay"] == len(panels)
    assert ui.inputs == [("launch", "com.neowizgames.game.browndust2"), ("close", 0), ("close", 1), ("close", 2)]
    events = [json.loads(line) for line in (Path(result["log_dir"]) / "actions.jsonl").read_text().splitlines()]
    assert sum(row.get("category") == "workflow_screen_changed" for row in events) == 5


def test_reordered_cli_queue_runs_draw_before_startup(tmp_path, monkeypatch, capsys):
    ui = AlreadyOpenGame("home")
    ui.phase = "category"
    monkeypatch.setattr(main, "ADB", lambda *args: SimpleNamespace(connect=lambda: None))
    monkeypatch.setattr(main, "MobileRuntime", lambda adb: ui)
    monkeypatch.setattr(main, "RemoteVisionModel", lambda *args: pytest.fail("Unexpected model call"))
    monkeypatch.setattr("app_automation.apps.browndust2.gacha.RapidOcrTextBackend", lambda: ui)
    config = tmp_path / "config.yaml"
    config.write_text("logs_dir: records\nlimits: {settle_seconds: 0}\n")

    status = main.main(["--config", str(config), "run", "browndust2", "--goal", "抽取所有免费卡池",
                        "--then-task", "开始游戏", "--local-workflow", "--allow-free-gacha", "--max-free-draws", "7"])
    output = capsys.readouterr()
    assert status == 0, output.out + output.err
    completed = [line.split(":")[0] for line in output.out.splitlines() if ": completed" in line]
    assert completed == ["autonomous_request", "start_game"]
    assert ("commit", 0) in ui.inputs
    launch = ("launch", "com.neowizgames.game.browndust2")
    assert ui.inputs[-1] == launch and ui.inputs.count(launch) == 1


@pytest.mark.parametrize("scene,actions", [
    ("world", ["world", "move", "casino", "bonus", "notice"]),
    ("move", ["move", "casino", "bonus", "notice"]),
    ("home", []),
])
def test_start_game_returns_to_the_lobby_from_the_current_screen(tmp_path, monkeypatch, scene, actions):
    ui = AlreadyOpenGame(scene)
    result, = start(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    assert result["workflow"]["completion_outcome"] == ("completed" if actions else "already_done")
    assert ui.phase == "home" and result["workflow"]["node"] == "lobby_ready"
    assert ui.inputs == [("launch", "com.neowizgames.game.browndust2"), *(("navigate", page) for page in actions)]


@pytest.mark.parametrize("scene", ["category", "result"])
def test_start_game_returns_from_a_gacha_page_without_opening_a_draw(tmp_path, monkeypatch, scene):
    class GachaPage(AlreadyOpenGame):
        captures = 0

        def screenshot(self):
            if self.phase in {"result", "category"}:
                self.captures += 1
            return super().screenshot()

        def tap(self, x, y):
            assert self.captures >= 2 and 60 < x < 150 and 2770 < y < 2940
            self.captures = 0
            self.inputs.append(("navigate", self.phase))
            self.phase = {"result": "category", "category": "home"}[self.phase]

    ui = GachaPage(scene)
    result, = start(tmp_path, monkeypatch, ui)
    assert result["status"] == "completed", result["reason"]
    assert result["workflow"]["node"] == "lobby_ready" and ui.phase == "home"
    assert ui.inputs[1:] == ([("navigate", "result")] if scene == "result" else []) + [("navigate", "category")]


@pytest.mark.parametrize("scene", ["confirm", "unknown"])
def test_start_game_stops_without_input_on_unrecognized_or_confirmation_screen(tmp_path, monkeypatch, scene):
    ui = AlreadyOpenGame(scene)
    result, = start(tmp_path, monkeypatch, ui)
    assert result["status"] == "stopped" and result["executed_actions"] == 0, result
    assert ui.phase == scene and ui.inputs == [("launch", "com.neowizgames.game.browndust2")]


def test_lobby_recheck_rejects_other_known_screens():
    ui = LifecycleUI()
    observer = StartGameObserver(ui)
    workflow = StartGameWorkflow(observer)

    def observe(scene):
        ui.phase = scene
        return observer.observe(ui.screenshot())

    decision = workflow.propose(observe("home"))
    assert decision.move.action == "finish"
    for scene in ("loading", "title", "move", "world", "category", "confirm"):
        with pytest.raises(WorkflowViolation):
            workflow.validate_candidate(observe(scene), decision)
    assert ui.inputs == []


def test_lobby_completion_survives_missing_gacha_and_one_pixel_drift():
    ui = LifecycleUI()
    ui.phase = "home"
    observer = StartGameObserver(ui)
    workflow = StartGameWorkflow(observer)
    screen = ui.screenshot()
    before = observer.observe(screen)
    decision = workflow.propose(before)
    assert decision.move.action == "finish"
    spans = ui.text[screen.fingerprint]
    ui.text[screen.fingerprint] = [
        span.model_copy(update={"bounds": span.bounds.model_copy(update={
            "left": span.bounds.left + 1, "right": span.bounds.right + 1})})
        for span in spans if span.text not in {"抽抽乐", "返回战场"}]
    after = observer.observe(screen)
    assert before.classified_scene == after.classified_scene == LOBBY
    workflow.validate_candidate(after, decision)
    workflow.complete(after)
    assert ui.inputs == []


@pytest.mark.parametrize("labels", [
    {"角色", "背包", "任务", "活动"},        # One row alone.
    {"我的小屋", "好友", "商店", "活动"},  # Too little of the main menu.
])
def test_partial_lobby_menus_do_not_finish(labels):
    ui = LifecycleUI()
    ui.phase = "home"
    observer = StartGameObserver(ui)
    screen = ui.screenshot()
    ui.text[screen.fingerprint] = [s for s in ui.text[screen.fingerprint] if s.text in labels]
    assert StartGameWorkflow(observer).propose(observer.observe(screen)).move.action == "wait"


def test_return_home_uses_the_exploration_toolbar_without_arena_text_or_movement_pad():
    ui = LifecycleUI()
    observer = StartGameObserver(ui)
    workflow = StartGameWorkflow(observer)
    image = Image.new("RGB", (1904, 3040), "#303848")
    resources = PROJECT_ROOT / "apps/browndust2/resources/startup"

    def observe():
        stream = BytesIO()
        image.save(stream, format="PNG")
        screen = Screenshot.from_png(stream.getvalue())
        ui.text[screen.fingerprint] = []
        return observer.observe(screen)

    for icon, xy in (("world-home", (895, 2808)), ("world-bag", (1572, 2804))):
        with Image.open(resources / (icon + ".png")) as crop:
            image.paste(crop, xy)
    assert workflow.propose(observe()).move.action == "wait"
    with Image.open(resources / "world-party.png") as crop:
        image.paste(crop, (240, 2810))
    decision = workflow.propose(observe())
    assert decision.move.action == "tap" and workflow.node.id == "startup_home"
    workflow.validate_candidate(observe(), decision)
    ui.phase = "world"
    workflow.validate_candidate(observer.observe(ui.screenshot()), decision)


@pytest.mark.parametrize("scenario", ["portrait", "landscape_desktop", "landscape_at_launch",
                                      "landscape_before_input", "stuck_landscape"])
def test_start_game_turns_a_landscape_display_to_portrait(tmp_path, monkeypatch, scenario):
    enable_override = ("shell", "wm", "set-ignore-orientation-request", "true")
    portrait_angle = 3 if scenario == "landscape_at_launch" else 0
    lock_portrait = ("shell", "wm", "user-rotation", "lock", str(portrait_angle))
    original_mode = "lock 1" if scenario == "landscape_desktop" else "free"
    original_settings = ({"user_rotation": "1", "accelerometer_rotation": "0"} if scenario == "landscape_desktop"
                         else {"user_rotation": "3", "accelerometer_rotation": "1"})
    display_dump = f"Display: mDisplayId=0\n  mPortraitRotation=ROTATION_{90 * portrait_angle}\n"
    adb = FakeADB(values=original_settings, ignore=lambda args: args == enable_override,
                  wm_user_rotation=original_mode, display_dump=display_dump,
                  wm_size="Physical size: 3040x1904" if portrait_angle else "Physical size: 1904x3040")
    landscape_frame = frame(size=(3040, 1904))

    class RotatingUI(LifecycleUI):
        game_captures = 0
        applied_locks = 0
        portrait = scenario != "landscape_desktop"

        def screenshot(self):
            # The simulated screen rotates only when Android gets the actual WM command.
            locks = adb.calls.count(lock_portrait)
            if locks > self.applied_locks:
                self.portrait = True
                self.applied_locks = locks
            if self.phase != "desktop":
                self.game_captures += 1
                if (scenario == "stuck_landscape"
                        or (scenario == "landscape_at_launch" and self.game_captures == 1)
                        or (scenario == "landscape_before_input" and self.game_captures == 2)):
                    self.portrait = False
            if not self.portrait:
                return landscape_frame
            return super().screenshot()

    ui = RotatingUI()
    runtime = MobileRuntime(adb)
    ui.display_rotation = runtime.display_rotation
    ui.reapply_display_rotation = runtime.reapply_display_rotation
    desktop = ui.screenshot()
    assert (desktop.width > desktop.height) == (scenario == "landscape_desktop")

    result, = start(tmp_path, monkeypatch, ui)

    assert result["api_calls"] == 0
    assert enable_override in adb.calls
    launch = ("launch", "com.neowizgames.game.browndust2")
    events = [json.loads(row) for row in (Path(result["log_dir"]) / "actions.jsonl").read_text().splitlines()]
    if scenario == "stuck_landscape":
        assert result["status"] == "stopped" and "3040×1904" in result["reason"]
        assert result["last_screenshot"]
        assert result["executed_actions"] == 0
        assert ui.inputs == [launch]
    else:
        assert result["status"] == "completed", result["reason"]
        assert ui.inputs == [launch, *(("navigate", phase) for phase in ("title", "world", "move", "casino",
                                                                         "bonus", "notice"))]
        assert ui.phase == "home"
    if scenario in {"landscape_at_launch", "landscape_before_input"}:
        assert any(event["event"] == "display_portrait_verified" and event["observed_size"] == [1904, 3040]
                   for event in events)
    if scenario == "landscape_before_input":
        assert any(event["event"] == "candidate_rejected" and "orientation" in event["feedback"]["reason"]
                   for event in events)
        assert ui.inputs.count(("navigate", "title")) == 1
    assert adb.wm_user_rotation == original_mode
    assert adb.values == original_settings
    assert adb.wm_fixed == "default" and adb.wm_ignore == "false"


def test_start_game_dry_run_does_not_rotate_a_landscape_screen(tmp_path, monkeypatch):
    ui = LifecycleUI()
    ui.display_rotation = lambda _: pytest.fail("Dry run must not lock the display")
    ui.reapply_display_rotation = lambda _: pytest.fail("Dry run must not rotate the display")
    screen = frame(size=(3040, 1904))
    ui.text[screen.fingerprint] = []
    ui.screenshot = lambda: screen
    result, = start(tmp_path, monkeypatch, ui, dry_run=True)
    assert result["status"] == "dry_run" and ui.inputs == []


def test_pending_draw_preserves_device_and_never_starts_second_task(tmp_path, monkeypatch):
    interrupted = BatchUI(fault="unknown_receipt")
    previous = draw(tmp_path, monkeypatch, interrupted)
    assert previous["workflow"]["pending_submission"]
    filename = Path(previous["workflow"]["persistent_state"])
    before = filename.read_bytes()
    ui = LifecycleUI()
    result, = start(tmp_path, monkeypatch, ui, batch_goal())
    assert result["task_id"] == "start_game" and result["status"] == "stopped"
    assert "回执待核验" in result["reason"] and result["api_calls"] == 0
    assert ui.inputs == [] and ui.phase == "desktop" and filename.read_bytes() == before


def test_explicit_startup_preserves_default_tasks_and_cli_authorization(monkeypatch, capsys):
    game = load_game(PROJECT_ROOT / "apps", "browndust2")
    assert [task.id for task, _ in prepare_tasks(game, "browndust2")] == ["mail_reward"]
    monkeypatch.setattr(main, "ADB", lambda *args: pytest.fail("skill display must not access devices"))
    args = ["run", "browndust2", "--task", "start_game", "--then-goal", "抽取所有免费卡池", "--show-skill"]
    assert main.main(args) == 2
    assert main.main([*args, "--allow-free-gacha", "--max-free-draws", "4"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert [entry["task_id"] for entry in shown] == ["start_game", "autonomous_request"]
    assert shown[0]["autonomous_contract"] is None
    assert shown[1]["autonomous_contract"]["max_free_draws"] == 4


@pytest.mark.parametrize("startup, draw", [(True, False), (False, True), (True, True)])
def test_mail_sequence_resolves_selected_tasks_before_device_access(monkeypatch, capsys, startup, draw):
    monkeypatch.setattr(main, "ADB", lambda *args: pytest.fail("Task inspection accessed a device"))
    args = ["run", "browndust2", "--show-skill", "--task"]
    if startup:
        args.extend(["开始游戏", "--then-task"])
    args.append("邮箱物品领取")
    if draw:
        args.extend(["--then-goal", "抽取所有免费卡池"])
        assert main.main(args) == 2
        args.extend(["--allow-free-gacha", "--max-free-draws", "4"])
    assert main.main(args) == 0
    shown = json.loads(capsys.readouterr().out)
    expected = (["start_game"] if startup else []) + ["mail_reward"] + (["autonomous_request"] if draw else [])
    assert [entry["task_id"] for entry in shown] == expected
    mail = next(entry for entry in shown if entry["task_id"] == "mail_reward")
    assert mail["autonomous_contract"] is None and mail["skill"]["name"] == "browndust2:mail_reward"


@pytest.mark.parametrize("selection", [
    ["--then-task", "邮箱物品领取"],
    ["--task", "开始游戏", "--then-task", "不存在的任务"],
    ["--task", "开始游戏", "--then-task", "开始游戏"],
    ["--goal", "抽取所有免费卡池", "--then-task", "邮箱物品领取"],
    ["--goal", "抽取所有免费卡池", "--allow-free-gacha", "--then-task", "开始游戏", "--then-task", "start_game"],
])
def test_invalid_followup_task_is_rejected_before_launch(monkeypatch, selection):
    monkeypatch.setattr(main, "ADB", lambda *args: pytest.fail("Invalid sequence accessed a device"))
    assert main.main(["run", "browndust2", *selection]) == 2


def test_failure_during_first_setup_closes_all_prepared_observers(tmp_path, monkeypatch):
    closed = []
    def fail(*args):
        raise RuntimeError("initialization error")
    fake_jobs = [SimpleNamespace(observer=SimpleNamespace(close=lambda i=i: closed.append(i)), configure_storage=fail)
                 for i in (1, 2)]
    monkeypatch.setattr("app_automation.runner.prepare_sequence_workflows", lambda *args: fake_jobs)
    with pytest.raises(RuntimeError, match="initialization error"):
        start(tmp_path, monkeypatch, LifecycleUI(), batch_goal())
    assert sorted(closed) == [1, 2]
