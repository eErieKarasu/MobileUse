from copy import deepcopy
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
import pytest

from mobile.adb import DeviceError
from scripts.accept_browndust_free import DesktopStartDevice, accepted, save_final_frame


@pytest.mark.parametrize(("category", "progress", "total"), [
    ("costume", "13", "100"),
    ("equipment", "30", "1000"),
])
def test_y700_batch_result_receipt(category, progress, total):
    pytest.importorskip("rapidocr")
    from app_automation.apps.browndust2.gacha_batch import BATCH_CONFIRM, BATCH_RESULT, BatchFreeDrawWorkflow, BatchGachaObserver
    from perception.rapid_text import RapidOcrTextBackend
    from perception.screenshot import Screenshot
    from tasks.graph import PendingTransition

    # From 172421_autonomous_request_51469e6b, 2026-11-26. Each source SHA-256
    # matches the accepted submission's receipt.frame_fingerprint:
    # costume  step_027_review.png  687dd11c278a88affef13c8b2eeb1848ec24fe064a2f801caf486370f298dce5
    # equipment step_040_review.png 05f5520ffa9948371b72401ce74b5401daa87cb65f395c050b7e0d225a9ab2dd
    # Keep native pixels for the paid HUD, card borders, progress and back
    # arrow. White canvas patches are averaged in 8x8 blocks; the rest is masked.
    fixture = Path(__file__).parent / "fixtures" / "browndust2-receipts" / (category + ".webp")
    buffer = BytesIO()
    with Image.open(fixture) as image:
        image.save(buffer, format="PNG")
    screen = Screenshot.from_png(buffer.getvalue())
    observer = BatchGachaObserver(RapidOcrTextBackend())
    result = observer.observe(screen)
    assert result.classified_scene == BATCH_RESULT
    assert result.element("batch_balance").attributes == {"paid": "0"}
    assert result.element("batch_result_back").attributes == {
        "count": "5", "progress": progress, "progress_total": total,
    }

    flow = BatchFreeDrawWorkflow(observer, {"抽取所有免费卡池"})
    flow.balance_before = {"paid": "0"}
    flow.category_in_flight = category
    flow.pending = PendingTransition(flow.nodes["commit_batch"], BATCH_CONFIRM)
    assert flow.effect(result).status == "transition_verified"


def test_acceptance_requires_two_receipts_unchanged_paid_balance_and_an_empty_pending_ledger():
    balance = {"paid": "0"}
    flow = dict(
        submissions={name: dict(count=2, receipt={"basis": "local_workflow_receipt"})
                     for name in ("costume", "equipment")},
        resumed=False, coverage_complete=True, pending_submission=False,
        balance_before=balance.copy(), balance_after=balance.copy(),
        cleared_categories={"costume": "frame1", "equipment": "frame2"},
    )
    result = dict(status="completed", api_calls=0, workflow=flow,
                  autonomy={"pending_action": None, "resource_transaction": None})
    audit = dict(blocked_network_attempts=0, source_unchanged=True, cold_start=True,
                 desktop_captured=True, after_captured=True)
    assert accepted(result, audit)
    older_report = deepcopy(result)
    older_report["workflow"]["balance_before"].update(free="61627", tickets="186")
    older_report["workflow"]["balance_after"].update(free="61527", tickets="185")
    assert accepted(older_report, audit)
    for mutate in (
        lambda r: r["workflow"].update(submissions={}),
        lambda r: r["workflow"]["submissions"]["costume"].update(count=0),
        lambda r: r["workflow"]["submissions"]["equipment"].update(receipt=None),
        lambda r: r["workflow"].update(resumed=True),
        lambda r: r.update(api_calls=1),
        lambda r: r["workflow"].update(pending_submission=True),
        lambda r: r["autonomy"].update(resource_transaction={"key": "in-flight"}),
        lambda r: r["workflow"]["balance_after"].update(paid="1"),
        lambda r: r["workflow"].update(balance_after={}),
        lambda r: r["workflow"].update(balance_before=None),
        lambda r: r["workflow"].update(balance_before={"paid": ""}, balance_after={"paid": ""}),
    ):
        changed = deepcopy(result)
        mutate(changed)
        assert not accepted(changed, audit)


@pytest.mark.parametrize("foreground", ["com.android.launcher", "com.android.settings"])
def test_acceptance_proves_desktop_before_launch(tmp_path, monkeypatch, foreground):
    commands = []

    def command(*args):
        commands.append(args)
        if args[:3] == ("shell", "cmd", "package"):
            return b"priority=0\ncom.android.launcher/.Launcher\n"
        if args[:4] == ("shell", "dumpsys", "activity", "activities"):
            return f"topResumedActivity=ActivityRecord{{ab u0 {foreground}/.Main t2}}".encode()
        if args[:2] == ("shell", "monkey"):
            return b"Events injected: 1"
        return b""

    adb = SimpleNamespace(command=command, assert_connected=lambda: None)
    audit = {}
    device = DesktopStartDevice(adb, tmp_path, audit)
    monkeypatch.setattr(device, "wait", lambda seconds: None)
    monkeypatch.setattr(device, "screenshot", lambda: SimpleNamespace(png=b"desktop evidence"))
    if foreground == "com.android.launcher":
        device.launch_app("com.test.game")
        assert audit == dict(cold_start=True, desktop_captured=True, desktop_package=foreground)
        assert (tmp_path / "before-run.png").read_bytes() == b"desktop evidence"
        assert commands[-1][:2] == ("shell", "monkey")
    else:
        with pytest.raises(DeviceError):
            device.launch_app("com.test.game")
        assert not audit and not (tmp_path / "before-run.png").exists()
        assert all(args[:2] != ("shell", "monkey") for args in commands)
    assert ("shell", "am", "force-stop", "com.test.game") in commands


def test_fresh_acceptance_with_unsettled_draw_never_prepares_desktop(tmp_path, monkeypatch):
    from app_automation.config import load_game
    from app_automation.apps.browndust2.autonomy import AutonomousRequest
    from scripts.accept_browndust_free import ROOT
    from core.settings import Settings
    from tasks.runner import run_tasks
    from test_browndust_batch_gacha import BatchUI, run

    ui = BatchUI(fault="interrupt_after_submit")
    ui.adb = SimpleNamespace(serial="test-y700")
    interrupted = run(tmp_path, monkeypatch, ui)
    assert interrupted["workflow"]["pending_submission"]
    state, = (tmp_path / ".state/browndust2").glob("*-free-batch.json")
    original = state.read_bytes()

    def forbidden(*args):
        pytest.fail("Desktop preparation accessed a device with an outstanding submission")

    audit = {}
    device = DesktopStartDevice(SimpleNamespace(serial=ui.adb.serial, command=forbidden), tmp_path, audit)
    result, = run_tasks(
        device, None, None, Settings(), load_game(ROOT / "apps", "browndust2"), "browndust2", tmp_path,
        local_workflow=True, launch=True, require_fresh_workflow=True,
        autonomous_request=AutonomousRequest(goal="抽取所有免费卡池", allow_free_gacha=True, max_free_draws=10),
    )
    assert result["status"] == "stopped" and result["workflow"]["pending_submission"]
    assert "恢复" in result["reason"] and result["api_calls"] == 0
    assert state.read_bytes() == original and not audit and not (tmp_path / "before-run.png").exists()


def test_acceptance_end_image_belongs_to_its_run(tmp_path):
    logs = tmp_path / "logs"
    run = logs / "run"
    run.mkdir(parents=True)
    evidence = tmp_path / "acceptance"
    evidence.mkdir()
    result = dict(log_dir=str(run), last_screenshot=None)
    assert not save_final_frame(result, logs, evidence)
    assert not (evidence / "after-run.png").exists()
    result["last_screenshot"] = "step_091_verified_retry_1.png"
    (run / result["last_screenshot"]).write_bytes(b"last observed frame")
    assert save_final_frame(result, logs, evidence)
    assert (evidence / "after-run.png").read_bytes() == b"last observed frame"
    (run / "step_001.png").symlink_to(evidence / "after-run.png")
    with pytest.raises(ValueError, match="screenshot path"):
        save_final_frame({**result, "last_screenshot": "step_001.png"}, logs, evidence)
