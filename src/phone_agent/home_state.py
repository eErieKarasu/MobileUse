"""Verify Android launcher surfaces from native system state."""
from functools import partial

from mobile.adb import DeviceError, DeviceOffline, DeviceUnauthorized
from mobile.desktop import DesktopQuery
from phone_agent.control import ChatHalted


HOME_RECEIPT = "已向设备发送 Home 键。"
RECENTS_RECEIPT = "已发送最近任务按键。"
NAVIGATION_TARGETS = {"home": "系统桌面已在前台。", "recents": "最近任务界面已在前台。"}
_LAUNCHER_STATES = {"launcher", "launcher_package"}


def before_navigation(turn, action):
    query: DesktopQuery = "recents" if action == "recents" else "before_home"
    state, _ = launcher_status(turn.device, turn.remaining, query=query)
    if state == "locked":
        raise ChatHalted("设备已锁定，请先解锁。")
    return state


def navigation_effect(turn, action, initial, changes, *, previous_package=None):
    """Only Home can upgrade inconclusive evidence to a read-only visual check."""
    steps, remaining = turn.steps, turn.remaining
    steps.update("verifying")
    query: DesktopQuery = "return_from_app" if initial == "away" else "current"
    receipt = HOME_RECEIPT
    if action == "recents":
        query, receipt = "recents", RECENTS_RECEIPT
    last, reason = "unknown", "设备未能提供确定的系统桌面状态。"

    def matched(state):
        if action == "home":
            return state == "home"
        if state == "recents":
            return True
        # Many OEM launchers host Overview inside the launcher package rather than a type=recents task.
        return state in _LAUNCHER_STATES and initial in {"away", "unknown"}

    def probe():
        nonlocal last, reason
        last, reason = launcher_status(turn.device, remaining, query=query, previous_package=previous_package)
        return matched(last) or last == "locked"

    try:
        if initial is None:
            changes.wait(min(turn.limits.settle_seconds, remaining()))
        elif action == "recents" and initial in _LAUNCHER_STATES:
            changes.wait_until(probe, timeout=min(turn.limits.settle_seconds, 0.5), interval=0.25)
            if last in _LAUNCHER_STATES:
                return NAVIGATION_TARGETS[action]
        else:
            changes.wait_until(probe, timeout=1.5, interval=0.25)
    except (DeviceOffline, DeviceUnauthorized) as exc:
        turn.control.check()
        raise ChatHalted(receipt + exc.user_reason) from exc
    if matched(last):
        return NAVIGATION_TARGETS[action]
    if last == "unknown" and action == "home":
        steps.update("verifying", observation=reason + "已转用视觉核验。")
        return None
    detail = "未能确认最近任务界面。" if action == "recents" else "系统桌面尚未显示。"
    if last == "locked":
        detail = "设备仍处于锁定状态。"
    elif last == "unknown" and reason:
        detail += reason
    steps.update("unverified", effect="unclear", evidence=receipt + detail)
    raise ChatHalted(receipt + detail)


def launcher_status(device, remaining, *, query: DesktopQuery, previous_package=None):
    read = getattr(device, "desktop_state", None)
    read_for_key = getattr(device, "home_key_state", None)
    if callable(read_for_key):
        read = partial(read_for_key, query=query)
    if not callable(read):
        return None, "设备未提供桌面状态查询。"
    remaining()
    try:
        state = read(remaining)
        remaining()
    except (DeviceOffline, DeviceUnauthorized):
        remaining()
        raise
    except DeviceError:
        remaining()
        return "unknown", "系统桌面状态查询未能完成。"
    if state.kind == "unknown":
        return "unknown", getattr(state, "reason", "") or "系统未能确定桌面窗口。"
    if state.kind in _LAUNCHER_STATES and query in {"current", "return_from_app"}:
        return "home", ""
    return state.kind, getattr(state, "reason", "")
