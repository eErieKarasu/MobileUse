"""Create a device conversation only when a user submits a chat message."""
from contextlib import ExitStack
from datetime import datetime
from functools import lru_cache, partial
from io import BytesIO
from pathlib import Path
import os

import yaml
from dotenv import load_dotenv
from pydantic import ValidationError

from core.paths import PROJECT_ROOT
from mobile.adb import ADB, DeviceError, DeviceOffline, DeviceUnauthorized
from mobile.control import DeviceControlBusy
from mobile.device import MobileRuntime
from models.base import DeferredVisionModel, ModelError, ModelResponseError, ModelTimeout
from models.live import ChatPlanner, RealtimePlanner
from models.remote import RemoteVisionModel
from perception.screenshot import ScreenshotError
from phone_agent.app_open import AppOpenBlocked, AppOpenFailed, requested_app
from phone_agent.events import EventBus, TraceRecorder, write_search_log
from phone_agent.live import LiveSession
from phone_agent.loop import ChatControl, ChatHalted, PhoneChat
from phone_agent.search_diagnostics import save_review_frames
from phone_agent.search_ocr import SearchTextReader
from phone_agent.search_visual import GeometryConflict, ReadbackConflict
from phone_agent.steps import explain_safety_violation
from runtime.policy import SafetyViolation
from core.settings import load_settings


class _ModelConfigurationError(Exception):
    """The requested visual model could not be configured for this turn."""


def _write_search_log(root, fields, *, readback=False):
    return write_search_log(root, fields, readback=readback, now=datetime.now().astimezone())


def encode_phone_image(space, screen):
    """Only normalized coordinates are invariant to resizing. Keep pixel contracts 1:1."""
    if max(screen.width, screen.height) <= 1024:
        return screen.png, "png", screen.width, screen.height
    image = screen.image()
    if space == "normalized_1000":
        image.thumbnail((1024, 1024))
    output = BytesIO()
    image.save(output, format="JPEG", quality=88)
    if image.size == (screen.width, screen.height) and len(screen.png) <= output.tell():
        return screen.png, "png", screen.width, screen.height
    return output.getvalue(), "jpeg", image.width, image.height


def run_configured_chat(config_path: Path, goal: str, history: list[dict], control: ChatControl,
                        on_message, *, expected_serial=None, on_target=None, text_input=None, resolve_device=None,
                        on_step=None, prepare_search_replacement=None, logs_root: Path | None = None,
                        on_search_result=None, live=False, on_live=None, live_video=None) -> dict:
    name = requested_app(goal)
    request = None
    recorder = None
    root = None
    try:
        control.check()
        try:
            settings = load_settings(config_path)
        except (OSError, ValueError, yaml.YAMLError):
            return dict(status="failed", reason="无法读取设备或模型配置，请检查面板使用的配置文件。")

        root = logs_root if logs_root is not None else config_path.resolve().parent / settings.logs_dir
        event_bus = EventBus()
        def record_geometry(measurements):
            if _write_search_log(root, measurements):
                recorder.last_logged_geometry = measurements

        planner_config = settings.phone_model or settings.model
        guard_config = settings.guard_model or planner_config
        # Keep the actual wire bytes only for this turn (planning, review and diagnostics).
        encode = lru_cache(maxsize=3)(encode_phone_image)
        recorder = TraceRecorder(
            on_step=on_step,
            on_target=on_target,
            on_search_geometry=record_geometry,
            on_search_readback=partial(_write_search_log, root, readback=True),
            on_search_review_frame=partial(save_review_frames, root, encode=encode,
                                           planner_space=planner_config.coordinate_space,
                                           guard_space=guard_config.coordinate_space),
        )
        recorder.attach(event_bus)

        with ExitStack() as resources:
            def make_model(config):
                control.check()
                load_dotenv(config_path.resolve().parent / ".env", override=False, interpolate=False)
                try:
                    model = RemoteVisionModel(config)
                    model.image_encoder = partial(encode, config.coordinate_space)
                except ValueError as exc:
                    raise _ModelConfigurationError from exc
                resources.callback(model.close)
                return model

            planner = DeferredVisionModel(lambda: make_model(planner_config))
            guard = DeferredVisionModel(lambda: make_model(settings.guard_model)) if settings.guard_model else planner
            if live:
                if live_video is None or not expected_serial:
                    raise ChatHalted("Live 需要已选设备和实时画面来源。")
                load_dotenv(config_path.resolve().parent / ".env", override=False, interpolate=False)
                realtime = settings.phone_live.realtime
                configs = [planner_config, guard_config] + ([realtime] if realtime else [])
                if any(not c.name.strip() or not os.environ.get(c.api_key_env) for c in configs):
                    raise ChatHalted("请先配置手机视觉模型、审查模型和 Live 所需的 API 凭据。")

                def open_planner():
                    if realtime:
                        return RealtimePlanner.connect(realtime, os.environ[realtime.api_key_env])
                    model = RemoteVisionModel(planner_config)
                    model.image_encoder = partial(encode, planner_config.coordinate_space)
                    return ChatPlanner(model)

            control.check()
            device = settings.device
            adb = ADB(device.adb_executable(PROJECT_ROOT), device.serial, device.timeout_seconds)
            serial = resolve_device(adb) if resolve_device else adb.connect()
            if expected_serial is not None and expected_serial != serial:
                return dict(status="failed", reason="连接的设备已改变，请重新连接镜像。")
            reader = SearchTextReader()
            request = PhoneChat(goal, history, control, on_message, on_target, text_input, on_step,
                                on_search_result=on_search_result,
                                prepare_search_replacement=prepare_search_replacement,
                                read_search_text=reader.read, read_search_completions=reader.has_completions,
                                event_bus=event_bus,
                                on_search_geometry=recorder.on_search_geometry,
                                on_search_readback=recorder.on_search_readback,
                                on_search_review_frame=recorder.on_search_review_frame)
            if live:
                # A separate read-only encoder survives hiding or reconnecting the web preview.
                video_adb = ADB(adb.executable, serial, device.timeout_seconds)
                progress = partial(on_live, transport="realtime" if realtime else "chat") if on_live else None
                request.live = LiveSession(settings.phone_live, control, partial(live_video, video_adb),
                                           open_planner, progress, timeout=(realtime or planner_config).timeout_seconds)
            from tasks.runner import run_tasks
            result, = run_tasks(MobileRuntime(adb), planner, guard, settings, phone_chat=request)
            return result
    except (ReadbackConflict, GeometryConflict) as exc:
        reason = str(exc)
        fields = exc.geometry if isinstance(exc, GeometryConflict) else {"reason": reason}
        last_logged = recorder.last_logged_geometry if recorder else None
        if fields is not last_logged and root is not None and not _write_search_log(root, fields):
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
    except ModelTimeout:
        reason = "等待模型回复超时，我没能确认任务结果。"
    except ModelResponseError:
        reason = "无法解析模型服务的响应内容，已停止操作。"
    except ModelError:
        reason = "模型服务未能完成请求，已停止操作。"
    except ValidationError as exc:
        if any(error["type"] == "json_invalid" for error in exc.errors(include_input=False)):
            reason = "模型回复不是有效的 JSON，已停止操作。"
        else:
            reason = "模型返回的动作或审查结果不符合要求，已停止操作。"
    except ValueError:
        reason = "无法处理本次操作参数，已停止操作。"
    except SafetyViolation as exc:
        reason = explain_safety_violation(exc)
    return dict(status="failed", reason=reason)
