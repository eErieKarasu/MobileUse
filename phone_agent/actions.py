"""Apply reviewed phone inputs and supervise the system Home key."""
from time import monotonic

from pydantic import ValidationError

from core.planning import coordinate_bound_schema
from mobile.actions import execute
from mobile.coordinates import convert_coordinates
from mobile.adb import DeviceError, DeviceOffline, DeviceUnauthorized
from models.base import ModelError
from perception.screenshot import ScreenshotError
from phone_agent.control import ChatHalted
from phone_agent.decisions import HOME_REVIEW, home_candidate
from phone_agent.home_state import HOME_RECEIPT, before_home, home_effect
from phone_agent.steps import dispatch_input
from runtime.policy import SafetyViolation
from safety.freshness import FreshnessViolation, validate_freshness


def apply_move(device, move, chat, serial):
    if move.action == "home":
        device.home()
    elif move.action == "text":
        if chat.text_input is not None and chat.text_input(serial, move.args.text):
            return
        chat.control.check()
        type_ascii = getattr(device, "type_ascii", None)
        if not callable(type_ascii):
            raise ChatHalted("当前设备没有可用的文字输入通道。")
        try:
            type_ascii(move.args.text)
        except ValueError:
            raise ChatHalted("这段文字需要镜像的文本输入通道。请连接设备镜像后再试。") from None
    else:
        execute(device, move)


def review_candidate(guard_model, screen, decision, context, remaining):
    reply = guard_model.review(screen, decision, context, remaining())
    remaining()
    return context["_model_binding"].guard_schema.model_validate_json(reply.raw)


def page_evidence(review):
    """A reason only identifies the reviewed page if both continuity checks agree."""
    return review.reason.strip() if review.same_page and review.target_unchanged else ""


def read_device(device, method, remaining):
    """Optional Android evidence. A disconnected device or an expired turn must stop."""
    remaining()
    try:
        read = getattr(device, method, None)
        return read() if callable(read) else None
    except (DeviceOffline, DeviceUnauthorized):
        raise
    except DeviceError:
        return None
    finally:
        remaining()


def read_decision(schema, reply, screen):
    if reply.coordinate_space == "original_pixel":
        return schema.model_validate_json(reply.raw)
    if reply.coordinate_space != "normalized_1000":
        raise ValueError("模型返回了无法识别的屏幕坐标。")
    wire = coordinate_bound_schema(schema, reply.coordinate_space)
    candidate = wire.model_validate_json(reply.raw)
    # Validate pixels with the unbounded pixel schema, including canvases wider than 1000.
    return convert_coordinates(schema.model_validate(candidate.model_dump()), screen, to_pixels=True)


def check_input_frames(reference, reviewed, latest, decision, guard, limits):
    validate_freshness(reference, reviewed, latest, decision, guard, limits.pre_action_change_threshold)
    if monotonic() - min(frame.captured_at for frame in (reference, reviewed, latest)) > limits.max_observation_age_seconds:
        raise FreshnessViolation("Observation expired", user_reason="本轮截图已超过有效时间。")


def review_current(turn, candidate, context):
    """Independently review a host action against one freshly captured screen."""
    screen = turn.capture()
    turn.policy.validate(candidate, screen)
    guard = review_candidate(turn.guard, screen, candidate, context, turn.remaining)
    if candidate.move.action != "finish":
        turn.steps.current["review"] = guard.reason
    if monotonic() - screen.captured_at > turn.limits.max_observation_age_seconds:
        raise ChatHalted("核验截图已超过有效时间，无法确认当前页面。")
    turn.policy.validate_guard(guard)
    return screen, guard


def return_home(turn):
    device, chat, steps, remaining = turn.device, turn.chat, turn.steps, turn.remaining
    limits, context = turn.limits, {**turn.context, "_model_binding": HOME_REVIEW}
    steps.begin(1, "home", "返回桌面", expected="显示 Android 系统桌面。")

    home = home_candidate("home")
    initial = before_home(turn)
    if initial == "home":
        steps.update("verified", evidence="默认桌面窗口已在前台，UI 树显示主屏工作区和固定栏。")
        return dict(status="completed", reason="当前已在系统桌面。")
    previous_package = read_device(device, "foreground_package", remaining) if initial == "unknown" else None
    if initial is None or any(rule.strip() for rule in context["extra_forbidden"]):
        retries = min(1, limits.max_replans)
        for attempt in range(retries + 1):
            reviewed, guard = review_current(turn, home, context)
            if not page_evidence(guard):
                raise ChatHalted("当前画面不足以判断是否可以返回桌面。")
            if guard.completion_verified:
                if initial not in (None, "unknown"):
                    raise ChatHalted("系统状态与画面核验结果不一致，无法确认已在桌面。")
                steps.update("verified", evidence=guard.reason)
                return dict(status="completed", reason="当前已在系统桌面。")
            latest = turn.capture()
            try:
                check_input_frames(reviewed, reviewed, latest, home, guard, limits)
                break
            except FreshnessViolation as exc:
                if attempt == retries:
                    reason = exc.user_reason + "尚未发送 Home 键。"
                    steps.update("skipped", evidence=reason)
                    raise ChatHalted(reason) from exc
                steps.update("reviewing", observation=exc.user_reason + "输入前已要求重新审查。")

    if chat.on_step is None:
        chat.on_message("正在返回系统桌面。")
    dispatch_input(chat.control, remaining, steps, turn.context, device.home, move=home.move.model_dump(),
                   target=home.target, purpose="home", expected=steps.current["expected"], receipt=HOME_RECEIPT)
    evidence = home_effect(turn, initial, turn.changes, previous_package=previous_package)
    if evidence is None:
        try:
            _, guard = review_current(turn, home_candidate("finish"), context)
        except (ChatHalted, ModelError, ValidationError, DeviceError, ScreenshotError, SafetyViolation) as exc:
            chat.control.check()
            detail = str(exc) if isinstance(exc, ChatHalted) else "未取得有效的桌面核验结果。"
            raise ChatHalted(HOME_RECEIPT + detail) from exc
        if not (guard.completion_verified and page_evidence(guard)):
            steps.update("unverified", effect="unclear", evidence=HOME_RECEIPT + guard.reason)
            raise ChatHalted(HOME_RECEIPT + "未能从当前画面确认已回到系统桌面。")
        evidence = guard.reason
    turn.fact(evidence, action="home")
    return dict(status="completed", reason="已回到系统桌面。")
