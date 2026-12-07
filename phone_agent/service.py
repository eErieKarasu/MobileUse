"""Create a device conversation only when a user submits a chat message."""
from contextlib import ExitStack
from datetime import datetime
from functools import partial
import json
from pathlib import Path

import yaml
from dotenv import load_dotenv
from pydantic import ValidationError

from core.paths import PROJECT_ROOT
from mobile.adb import ADB, DeviceError, DeviceOffline, DeviceUnauthorized
from mobile.control import DeviceControlBusy
from mobile.device import MobileRuntime
from models.base import DeferredVisionModel, ModelError
from models.remote import RemoteVisionModel
from perception.screenshot import ScreenshotError
from phone_agent.app_open import AppOpenBlocked, AppOpenFailed, requested_app
from phone_agent.loop import ChatControl, ChatHalted, PhoneChat
from phone_agent.search_diagnostics import _owner_only, save_review_frames
from phone_agent.search_ocr import SearchTextReader
from phone_agent.search_visual import GeometryConflict, ReadbackConflict
from runtime.policy import SafetyViolation
from settings import load_settings


class _ModelConfigurationError(Exception):
    """The requested visual model could not be configured for this turn."""


def _write_search_log(root, fields, *, readback=False):
    now = datetime.now().astimezone()
    directory = root / "phone-search"
    if readback:
        directory = directory / "readback"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(directory / f"{now.date()}.jsonl", "a", encoding="utf-8", opener=_owner_only) as out:
            out.write(json.dumps({"timestamp": now.isoformat(), **fields}, ensure_ascii=False) + "\n")
        return True
    except (OSError, ValueError):
        return False


def run_configured_chat(config_path: Path, goal: str, history: list[dict], control: ChatControl,
                        on_message, *, expected_serial=None, on_target=None, text_input=None, resolve_device=None,
                        on_step=None, prepare_search_replacement=None, logs_root: Path | None = None) -> dict:
    name = requested_app(goal)
    request = None
    last_logged_geometry = None
    try:
        control.check()
        try:
            settings = load_settings(config_path)
        except (OSError, ValueError, yaml.YAMLError):
            return dict(status="failed", reason="无法读取设备或模型配置，请检查面板使用的配置文件。")

        root = logs_root if logs_root is not None else config_path.resolve().parent / settings.logs_dir

        def record_geometry(measurements):
            nonlocal last_logged_geometry
            if _write_search_log(root, measurements):
                last_logged_geometry = measurements

        with ExitStack() as resources:
            def make_model(config):
                control.check()
                load_dotenv(config_path.resolve().parent / ".env", override=False, interpolate=False)
                try:
                    model = RemoteVisionModel(config)
                except ValueError as exc:
                    raise _ModelConfigurationError from exc
                resources.callback(model.close)
                return model

            planner = DeferredVisionModel(lambda: make_model(settings.model))
            guard = DeferredVisionModel(lambda: make_model(settings.guard_model)) if settings.guard_model else planner
            control.check()
            device = settings.device
            adb = ADB(device.adb_executable(PROJECT_ROOT), device.serial, device.timeout_seconds)
            serial = resolve_device(adb) if resolve_device else adb.connect()
            if expected_serial is not None and expected_serial != serial:
                return dict(status="failed", reason="连接的设备已改变，请重新连接镜像。")
            reader = SearchTextReader()
            request = PhoneChat(goal, history, control, on_message, on_target, text_input, on_step,
                                prepare_search_replacement=prepare_search_replacement,
                                read_search_text=reader.read, read_search_completions=reader.has_completions,
                                on_search_geometry=record_geometry,
                                on_search_readback=partial(_write_search_log, root, readback=True),
                                on_search_review_frame=partial(save_review_frames, root))
            from tasks.runner import run_tasks
            result, = run_tasks(MobileRuntime(adb), planner, guard, settings, phone_chat=request)
            return result
    except (ReadbackConflict, GeometryConflict) as exc:
        reason = str(exc)
        fields = exc.geometry if isinstance(exc, GeometryConflict) else {"reason": reason}
        if fields is not last_logged_geometry and not _write_search_log(root, fields):
            reason += " 本地搜索日志未写入。"
        return dict(status="stopped", reason=reason)
    except ChatHalted as exc:
        return dict(status="stopped", reason=str(exc))
    except _ModelConfigurationError:
        reason = "请先配置视觉模型名称及对应的 API 凭据。"
    except DeviceControlBusy:
        reason = (f"暂时无法打开「{name}」。" if name else "") + "设备正在由其他任务控制，请在该任务结束后重试。"
    except (AppOpenFailed, AppOpenBlocked) as exc:
        reason = str(exc)
    except DeviceError as exc:
        if isinstance(exc, (DeviceOffline, DeviceUnauthorized)):
            reason = exc.user_reason
            if name:
                reason += f"尚未发送打开「{name}」的请求。" if request is None else f"暂时无法确认「{name}」是否已打开。"
        elif name:
            reason = f"未能取得设备响应，暂时无法确认「{name}」是否已打开。"
        else:
            reason = "无法确认设备响应，请检查 ADB、USB 连接和调试授权。"
    except ScreenshotError:
        reason = f"无法读取当前画面，暂时无法确认「{name}」是否已打开。" if name else "无法读取当前手机画面。"
    except (ValidationError, ModelError, ValueError):
        reason = "视觉模型未返回可执行的有效结果，请检查模型配置后重试。"
    except SafetyViolation:
        reason = "我没能确认这一步的目标、位置或授权范围，已停止操作。"
    return dict(status="failed", reason=reason)
