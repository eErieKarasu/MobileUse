"""One continuous desktop-to-free-draw acceptance; no credentials or remote models.

Run only with an unlocked, authorized Y700 and an already logged-in game.
This is an acceptance harness around the production run_tasks entry point.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mobile.adb import DeviceError
from mobile.device import MobileRuntime, PACKAGE_RE


class DesktopStartDevice(MobileRuntime):
    """Prepare the acceptance starting screen inside the bound workflow's launch."""

    def __init__(self, adb, evidence_dir, audit):
        super().__init__(adb)
        self.evidence_dir = evidence_dir
        self.audit = audit

    def launch_app(self, package_name):
        # run_tasks reaches this hook only after binding the skill, acquiring the
        # device's workflow lock, and passing the fresh-state/legacy checks.
        if not PACKAGE_RE.fullmatch(package_name):
            raise ValueError("Invalid Android package name")
        resolved = self.adb.command(
            "shell", "cmd", "package", "resolve-activity", "--brief", "--user", "current",
            "-a", "android.intent.action.MAIN", "-c", "android.intent.category.HOME",
        ).decode(errors="replace").splitlines()
        home, separator, activity = resolved[-1].strip().partition("/") if resolved else ("", "", "")
        if not separator or not activity or not PACKAGE_RE.fullmatch(home) or home == package_name:
            raise DeviceError("Cannot identify the Android home activity for desktop acceptance")
        self.adb.command("shell", "am", "force-stop", package_name)
        self.home()
        self.wait(1)
        self.assert_foreground(home)
        (self.evidence_dir / "before-run.png").write_bytes(self.screenshot().png)
        self.audit.update(cold_start=True, desktop_captured=True, desktop_package=home)
        super().launch_app(package_name)


def source_manifest():
    files = [ROOT / "main.py", ROOT / "settings.py", ROOT / "composition.py"]
    for name in ("agent", "models", "safety", "cli", "core", "runtime", "mobile", "perception",
                 "tasks", "games", "skills", "scripts", "tests"):
        files.extend(path for path in (ROOT / name).rglob("*")
                     if path.is_file() and path.suffix in {".py", ".yaml", ".png", ".md"})
    return {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(set(files))}


def accepted(result, audit):
    flow = result.get("workflow", {})
    submissions = flow.get("submissions", {})
    before, after = flow.get("balance_before"), flow.get("balance_after")
    paid = before.get("paid") if isinstance(before, dict) else None
    ledger = result.get("autonomy", {})
    return bool(result.get("status") == "completed" and result.get("api_calls") == 0
        and not audit.get("failure") and audit.get("cold_start") is True
        and audit.get("desktop_captured") is True and audit.get("after_captured") is True
        and audit["blocked_network_attempts"] == 0 and audit["source_unchanged"]
        and not flow.get("resumed") and flow.get("coverage_complete")
        and flow.get("pending_submission") is False and ledger.get("pending_action", True) is None
        and ledger.get("resource_transaction", True) is None
        and isinstance(paid, str) and paid.isascii() and paid.isdecimal()
        and isinstance(after, dict) and after.get("paid") == paid
        and set(flow.get("cleared_categories", {})) == {"costume", "equipment"}
        and set(submissions) == {"costume", "equipment"}
        and all(type(item.get("count")) is int and item["count"] > 0 and item.get("receipt")
                for item in submissions.values()))


def save_final_frame(result, logs_root, evidence_dir):
    """Use the last screenshot saved under the task lock, including on a stop."""
    name = result.get("last_screenshot")
    if name is None:
        return False
    run = Path(result["log_dir"]).resolve()
    frame = (run / name).resolve()
    if (not run.is_relative_to(logs_root.resolve()) or Path(name).name != name
            or frame.parent != run or not name.startswith("step_") or frame.suffix != ".png"):
        raise ValueError("Invalid final screenshot path")
    shutil.copyfile(frame, evidence_dir / "after-run.png")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adb", default=shutil.which("adb") or str(ROOT / "tools/platform-tools/adb"))
    parser.add_argument("--serial")
    parser.add_argument("--max-free-draws", type=int, default=10)
    parser.add_argument("--resume", action="store_true", help="Resume preserved state; never counts as continuous acceptance")
    args = parser.parse_args()
    started = datetime.now(ZoneInfo("Asia/Shanghai"))
    suffix = "recovery_local" if args.resume else "continuous_local"
    out = ROOT / "logs/y700-acceptance" / started.strftime("%Y-%m-%d") / (started.strftime("%H%M%S_") + suffix)
    out.mkdir(parents=True, exist_ok=False)
    audit = dict(started_at=started.isoformat(), blocked_network_attempts=0,
                 models_supplied=0, credentials_loaded=False, source_unchanged=False,
                 python_version=sys.version.split()[0])
    audit["mode"] = "recovery_only" if args.resume else "continuous_acceptance"

    def network_guard(event, arguments):
        if event == "socket.connect":
            address = arguments[1]
            if not isinstance(address, tuple) or address[0] not in {"127.0.0.1", "::1", "localhost"}:
                audit["blocked_network_attempts"] += 1
                raise RuntimeError("Outbound network is forbidden during local acceptance")

    sys.addaudithook(network_guard)
    from app_automation.config import load_game
    from app_automation.apps.browndust2.autonomy import AutonomousRequest
    from mobile.adb import ADB
    from settings import Limits, Settings
    from tasks.runner import run_tasks

    before = source_manifest()
    (out / "source-before.json").write_text(json.dumps(before, indent=2), encoding="utf-8")
    result = None
    try:
        adb = ADB(args.adb, args.serial)
        serial = adb.connect()
        model = adb.command("shell", "getprop", "ro.product.model").decode().strip()
        audit.update(device_serial=serial, device_model=model)
        policy = adb.command("shell", "dumpsys", "window", "policy").decode(errors="replace")
        if "showing=true" in policy.lower() or "mShowingLockscreen=true" in policy:
            raise RuntimeError("Device is locked; no input issued")
        device = MobileRuntime(adb) if args.resume else DesktopStartDevice(adb, out, audit)
        game = load_game(ROOT / "games", "browndust2")
        if args.resume:
            (out / "before-run.png").write_bytes(device.screenshot().png)
        request = AutonomousRequest(goal="抽取所有免费卡池", allow_free_gacha=True,
                                    max_free_draws=args.max_free_draws)
        settings = Settings(limits=Limits(max_steps=180, max_seconds=900, settle_seconds=1.5))
        result, = run_tasks(device, None, None, settings, game,
                            "browndust2", ROOT / "logs", project_root=ROOT,
                            local_workflow=True, autonomous_request=request, launch=not args.resume,
                            require_fresh_workflow=not args.resume)
        audit["legacy"] = result.get("workflow", {}).get("legacy_audit")
        audit["after_captured"] = save_final_frame(result, ROOT / "logs", out)
    except (Exception, KeyboardInterrupt) as exc:
        audit["failure"] = type(exc).__name__ + ": " + str(exc)
    finally:
        audit["source_unchanged"] = source_manifest() == before
        audit["finished_at"] = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()
        audit["full_acceptance_passed"] = bool(result and accepted(result, audit))
        audit["recovery_completed"] = bool(result and args.resume and result["status"] == "completed"
            and result["workflow"]["resumed"] and audit.get("after_captured") and not audit.get("failure")
            and result["api_calls"] == 0 and audit["blocked_network_attempts"] == 0
            and audit["source_unchanged"] and not result["workflow"]["pending_submission"]
            and result["autonomy"]["pending_action"] is None and result["autonomy"]["resource_transaction"] is None)
        (out / "acceptance.json").write_text(json.dumps(dict(audit=audit, result=result),
            ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(dict(evidence=str(out), passed=audit["full_acceptance_passed"],
                              recovery_completed=audit["recovery_completed"], reason=result.get("reason") if result else None,
                              failure=audit.get("failure")), ensure_ascii=False), flush=True)
    return 0 if audit["full_acceptance_passed"] or audit["recovery_completed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
