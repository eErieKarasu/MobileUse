from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from dotenv import load_dotenv
from pydantic import ValidationError

from app_automation.config import GameConfig, GameInfo, TaskConfig, load_game
from core.paths import PROJECT_ROOT
from core.settings import Settings, load_settings
from mobile.adb import ADB, DeviceError
from mobile.device import MobileRuntime
from models.remote import RemoteVisionModel
from perception.screenshot import ScreenshotError
from tasks.runner import run_tasks
from tasks.skills import prepare_sequence, prepare_sequence_workflows


ROOT = PROJECT_ROOT


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="MobileUse — Android application automation, remote mirroring and AI phone control")
    default_config = ROOT / "config.local.yaml" if (ROOT / "config.local.yaml").exists() else ROOT / "config.yaml"
    p.add_argument("--config", type=Path, default=default_config)
    commands = p.add_subparsers(dest="command", required=True)
    monitor = commands.add_parser('monitor',help='Start the local MobileUse workspace')
    monitor.add_argument('--port',type=int,default=8765)
    monitor.add_argument('--logs-dir',type=Path,help='Read history from this directory (defaults to the configured logs_dir)')
    from cli.vision import add_parser
    add_parser(commands, ROOT)
    from cli.mahjong import add_parser as add_mahjong_parser
    add_mahjong_parser(commands)
    from cli.replay import add_parser as add_replay_parser
    add_replay_parser(commands, ROOT)
    from cli.semantic import add_parser as add_semantic_parser
    add_semantic_parser(commands, ROOT)
    from cli.grounding import add_parser as add_grounding_parser
    add_grounding_parser(commands, ROOT)
    commands.add_parser("devices", help="List ADB device serials and authorization state")
    commands.add_parser("doctor", help="Check dependencies, model configuration and ADB")
    shot = commands.add_parser("screenshot", help="Save a device PNG without calling a model")
    shot.add_argument("--output", type=Path, default=ROOT / "logs" / "device.png")
    run = commands.add_parser("run", help="Run configured small tasks on the device")
    run.add_argument("game")
    run.add_argument("--device-serial", help="Use the selected ADB device for this run")
    selection = run.add_mutually_exclusive_group()
    selection.add_argument("--task", help="Enabled task ID or configured request alias, e.g. 邮箱物品领取")
    selection.add_argument("--goal", help="Explicit autonomous natural-language goal; no task alias match required")
    run.add_argument("--then-task", dest="followups", action="append", metavar="TASK",
                     type=lambda task: (task, None), help="Append a bound task to the execution order")
    run.add_argument("--then-goal", dest="followups", action="append", metavar="GOAL",
                     type=lambda goal: (None, goal), help="Append a bound free-batch goal to the execution order")
    run.add_argument("--allow-free-gacha", action="store_true", help="Authorize zero-currency/zero-ticket free draws for this autonomous request")
    run.add_argument("--max-free-draws", type=int, default=1, help="Maximum attempted pulls for an authorized autonomous request")
    run.add_argument("--show-skill", action="store_true", help="Show resolved skills without ADB or model calls")
    run.add_argument("--dry-run", action="store_true", help="Review one proposal; no input or app launch")
    run.add_argument("--launch", action="store_true", help="Launch configured game before the first task")
    run.add_argument("--local-workflow", action="store_true", help="Use a bound fixed workflow; goal mode permits bounded model recovery")
    demo = commands.add_parser("demo", help="Offline synthetic end-to-end verification")
    demo.add_argument("--scenario", choices=["success", "unsafe"], default="success")
    demo.add_argument("--logs-dir", type=Path, default=ROOT / "logs")
    from cli.autonomy import add_parser as add_autonomy_parser
    add_autonomy_parser(commands, ROOT)
    return p


def doctor(settings: Settings) -> int:
    executable = shutil.which(settings.device.adb_path)
    checks = {"python": sys.version.split()[0], "adb_found": bool(executable),
              "model_configured": bool(settings.model.name.strip()),
              "api_key_present": bool(os.environ.get(settings.model.api_key_env)),
              "guard_key_present": bool(os.environ.get((settings.guard_model or settings.model).api_key_env))}
    try:
        checks["devices"] = [d.__dict__ for d in ADB(settings.device.adb_path).devices()]
    except DeviceError as exc:
        checks["device_error"] = str(exc)
    print(json.dumps(checks, ensure_ascii=False, indent=2))
    connected = [d for d in checks.get("devices", []) if d["state"] == "device"]
    valid_device = any(d["serial"] == settings.device.serial for d in connected) if settings.device.serial else (
        len(checks.get("devices", [])) == len(connected) == 1)
    return 0 if all(checks[k] for k in ("adb_found", "model_configured", "api_key_present", "guard_key_present")) and valid_device else 2


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    models = []
    registry = None
    local_workflow = args.command == "run" and args.local_workflow
    credentials_loaded = False

    def load_credentials():
        nonlocal credentials_loaded
        if not credentials_loaded:
            load_dotenv(args.config.resolve().parent / ".env", override=False, interpolate=False)
            credentials_loaded = True

    def remote_model(config):
        load_credentials()
        return RemoteVisionModel(config)

    try:
        if args.command == 'mahjong':
            from cli.mahjong import run as analyze_mahjong
            return analyze_mahjong(args)
        if args.command == 'monitor':
            if not 1 <= args.port <= 65535:
                raise ValueError('Monitor port must be within 1..65535')
            from dashboard.server import serve
            serve(args.logs_dir,port=args.port,config_path=args.config)
            return 0
        if args.command in {"detect", "template"}:
            from cli.vision import run as detect
            return detect(args)
        if args.command == "replay":
            from cli.replay import run as replay
            return replay(args, ROOT)
        if args.command == "semantic-eval":
            from cli.semantic import run as semantic_eval
            return semantic_eval(args, ROOT)
        if args.command == "grounding-eval":
            from cli.grounding import run as grounding_eval
            return grounding_eval(args, ROOT)
        if args.command == "autonomy-demo":
            from cli.autonomy import run as autonomy_demo
            return autonomy_demo(args, ROOT)
        if args.command == "run":
            game = load_game(ROOT / "apps", args.game)
            from app_automation.composition import request_for_goal

            def resolve_goal(goal):
                if goal is None:
                    return None
                return request_for_goal(args.game, goal, allow_free_gacha=args.allow_free_gacha,
                                        max_free_draws=args.max_free_draws)

            autonomous_request = resolve_goal(args.goal)
            followups = [(task, resolve_goal(goal)) for task, goal in args.followups or []]
            if (autonomous_request is None and all(request is None for _, request in followups)
                    and (args.allow_free_gacha or args.max_free_draws != 1)):
                raise ValueError("Autonomous capability flags require an explicit --goal or --then-goal")
            prepared = prepare_sequence(game, args.game, args.task, ROOT, autonomous_request, followups=followups)
            local_workflow = local_workflow or bool(followups) or any(
                skill and skill.mode == "startup" for _, skill, _ in prepared)
            if args.show_skill:
                print(json.dumps([{"task_id": task.id, "skill": skill.metadata() if skill else None,
                                   "workflow": skill.workflow.model_dump() if skill and skill.workflow else None,
                                   "goal": task.goal,
                                   "autonomous_contract": request.model_dump() if request else None,
                                   "instructions": skill.instructions if skill else None}
                                  for task, skill, request in prepared], ensure_ascii=False, indent=2))
                return 0
            if local_workflow:
                from tasks.registry import default_registry
                registry = default_registry(load_settings(args.config).model, model_factory=remote_model)
                for job in prepared:
                    workflow, = prepare_sequence_workflows([job], ROOT, registry)
                    close = getattr(workflow.observer, "close", None)
                    if callable(close):
                        close()
                    del close, workflow
        if args.command == "demo":
            import tempfile
            from cli.demo import DemoModel, DemoRuntime
            settings = Settings()
            # Synthetic demo always has one deterministic mail task, independent of user edits.
            with tempfile.TemporaryDirectory() as demo_root:
                demo_path = Path(demo_root)
                prompt_dir = demo_path / "apps" / "demo" / "prompts"
                prompt_dir.mkdir(parents=True)
                (prompt_dir / "mail_reward.md").write_text("Claim free mail rewards in the synthetic demo.\n", encoding="utf-8")
                game = GameConfig(game=GameInfo(name="demo", package="com.synthetic.demo"),
                                  tasks=[TaskConfig(id="mail_reward", prompt="prompts/mail_reward.md")])
                model = DemoModel(args.scenario)
                results = run_tasks(DemoRuntime(), model, model, settings, game, "demo", args.logs_dir, project_root=demo_path)
            expected = "completed" if args.scenario == "success" else "stopped"
            ok = results[0]["status"] == expected
            if args.scenario == "unsafe":
                ok = ok and results[0]["executed_actions"] == 0 and "guard rejected" in results[0]["reason"]
            print("离线场景验证通过" if ok else "离线场景验证失败")
            return 0 if ok else 1
        if not local_workflow:
            load_credentials()
        settings = load_settings(args.config)
        if args.command == "doctor":
            return doctor(settings)
        serial = getattr(args, 'device_serial', None) or settings.device.serial
        adb = ADB(settings.device.adb_path, serial, settings.device.timeout_seconds)
        if args.command == "devices":
            for device in adb.devices():
                print(f"{device.serial}\t{device.state}")
            return 0
        if args.command == "screenshot":
            adb.connect()
            screen = MobileRuntime(adb).screenshot()
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_bytes(screen.png)
            print(f"{args.output.resolve()} ({screen.width} × {screen.height})")
            return 0
        if game.game.package == "com.example.replace_me":
            raise ValueError("Replace apps/<app>/app.yaml app.package with the installed app's package")
        if local_workflow:
            from models.base import DeferredVisionModel

            def model_for(config):
                return DeferredVisionModel(lambda: remote_model(config))
        else:
            model_for = remote_model
        model = model_for(settings.model)
        models.append(model)
        guard = model_for(settings.guard_model) if settings.guard_model else model
        if guard is not model:
            models.append(guard)
        adb.connect()
        logs = Path(settings.logs_dir)
        if not logs.is_absolute():
            logs = args.config.resolve().parent / logs
        results = run_tasks(MobileRuntime(adb), model, guard, settings, game, args.game,
                            logs, task_id=args.task, dry_run=args.dry_run, launch=args.launch,
                            project_root=ROOT, local_workflow=local_workflow, registry=registry,
                            autonomous_request=autonomous_request, followups=followups)
        return 0 if all(r["status"] in {"completed", "dry_run"} for r in results) else 1
    except (ValueError, ValidationError, OSError, DeviceError, ScreenshotError) as exc:
        # Pydantic errors can echo secrets from badly configured values: hide input in diagnostics.
        message = "Configuration validation failed: " + str(exc.errors(include_input=False)) if isinstance(exc, ValidationError) else str(exc)
        print("错误：" + message, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已中断。", file=sys.stderr)
        return 130
    finally:
        for model in models:
            model.close()
