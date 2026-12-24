"""Apply reviewed phone inputs and verify system navigation."""
from functools import partial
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
from phone_agent.home_state import HOME_RECEIPT, before_navigation, navigation_effect
from phone_agent.steps import dispatch_input
from runtime.policy import SafetyViolation
from perception.freshness import FreshnessViolation, validate_freshness


def apply_move(device, move, chat, serial):
    if move.action == "home":
        device.home()
    elif move.action == "recents":
        device.recents()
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


def review_text(turn, context, prompt, schema):
    review = getattr(turn.guard, "review_text", None)
    if not callable(review):
        raise ModelError("No text review available")
    reply = review(context, prompt, schema, turn.remaining())
    turn.remaining()
    return schema.model_validate_json(reply.raw)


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


def wait_for_step(ctx, decision, reference):
    """A change wakes the next observation. It never proves the expected result."""
    ctx.steps.update("executing")
    seconds = decision.move.args.seconds
    latest = None
    if (decision.expected_change or "").strip() and ctx.chat.live:
        ctx.chat.live.wait_for_change(reference, min(seconds, ctx.remaining()))
    elif (decision.expected_change or "").strip():
        def probe():
            nonlocal latest
            latest = ctx.capture()
            return reference.difference(latest) > ctx.limits.pre_action_change_threshold
        ctx.changes.wait_until(probe, timeout=seconds)
    else:
        ctx.changes.wait(seconds)
    ctx.steps.update("executed", evidence="本次等待已结束。")
    return latest


def _button_change(before, after, bounds):
    return before.target_difference(after, bounds, include_context=False, brightness_tolerance=12)


def check_repeat(ctx, last_input, decision, latest):
    if not last_input:
        return
    move = decision.move
    previous, screen = last_input
    if move.action == previous.action == "tap":
        box = decision.target_bounds
        same = (box.left <= previous.args.x <= box.right and box.top <= previous.args.y <= box.bottom
                and _button_change(screen, latest, box) <= ctx.limits.unchanged_threshold)
    else:
        same = previous == move and screen.difference(latest) <= ctx.limits.unchanged_threshold
    if same:
        ctx.steps.update("blocked", evidence="上次操作未见预期变化，已阻止重复操作。")
        raise ChatHalted("未能确认上次操作的效果，已停止重复操作。")


def dispatch_visual(ctx, state, decision, latest, *, previous, expected, purpose, foreground, window):
    """Shared final fence for visual navigation, including navigation inside a skill."""
    move, source = decision.move, state.package
    check_repeat(ctx, previous, decision, latest)
    if move.action == "tap":
        ctx.mark_target(latest, move.args.x, move.args.y, decision.target_bounds)

    def source_current():
        if (purpose == "launch_app" and not source) or (source and foreground() != source):
            raise FreshnessViolation("Foreground", user_reason="输入前，无法确认原来的前台应用。")
        if move.action in {"tap", "swipe", "back"} and window is not None and (
                not window or state.foreground_window(refresh=True) != window):
            raise FreshnessViolation("Window", user_reason="输入前焦点窗口已改变。")
        if monotonic() - latest.captured_at > ctx.limits.max_observation_age_seconds:
            raise FreshnessViolation("Expired", user_reason="派发前截图已超过有效时间。")
        if move.action == "swipe" and ctx.chat.live and ctx.chat.live.scroll_interrupted():
            raise FreshnessViolation("Live scroll", user_reason="实时观察发现可能的目标，先核对当前画面。")
        return True

    ctx.dispatch(partial(apply_move, ctx.device, move, ctx.chat, ctx.serial),
                 move=move.model_dump(), target=decision.target, expected=expected, purpose=purpose,
                 observation=decision.observation, validate=source_current)


def check_input_frames(reference, reviewed, latest, decision, guard, limits, *, navigation=False):
    if guard is None or (navigation and not decision.opens_app and decision.tap_purpose == "navigation"
            and guard.resource == "none" and guard.same_page and guard.target_unchanged and guard.background_only_change):
        for before, after in ((reference, reviewed), (reviewed, latest)):
            if before is after:
                continue
            if (before.width, before.height) != (after.width, after.height):
                raise FreshnessViolation("Rotation", user_reason="屏幕尺寸或方向已改变。")
            # Keep the complete control, excluding animated pixels outside it.
            delta = (_button_change(before, after, decision.target_bounds)
                     if decision.move.action == "tap" else before.max_tile_difference(after))
            if delta > limits.pre_action_change_threshold:
                raise FreshnessViolation("Target changed", user_reason="复拍时操作区域已改变。")
    else:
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
    initial = before_navigation(turn, "home")
    if initial == "home":
        turn.fact("默认桌面窗口已在前台，UI 树显示主屏工作区和固定栏。", action="home", dispatched=False)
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
                turn.fact(guard.reason, action="home", dispatched=False)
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
    evidence = navigation_effect(turn, "home", initial, turn.changes, previous_package=previous_package)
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
