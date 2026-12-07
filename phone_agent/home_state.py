"""Recognize the home workspace without confusing it with other launcher surfaces."""
from functools import partial

from mobile.adb import DeviceError, DeviceOffline, DeviceUnauthorized
from mobile.desktop import DesktopQuery
from phone_agent.control import ChatHalted


HOME_RECEIPT = "已向设备发送 Home 键。"


def before_home(turn):
    state, _ = _home_status(turn.device, turn.remaining, query="before_home")
    if state == "locked":
        raise ChatHalted("设备已锁定，请先解锁。")
    return state


def home_effect(turn, initial, changes, *, previous_package=None):
    """Return native evidence, or leave the same Home input pending visual verification."""
    steps, remaining = turn.steps, turn.remaining
    steps.update("verifying")
    last, reason = "unknown", "设备未能提供确定的系统桌面状态。"

    def probe():
        nonlocal last, reason
        last, reason = _home_status(turn.device, remaining, query="return_from_app" if initial == "away" else "current",
                                    previous_package=previous_package)
        return last in {"home", "locked"}

    try:
        if initial is None:
            changes.wait(min(turn.limits.settle_seconds, remaining()))
        else:
            changes.wait_until(probe, timeout=1.5, interval=.25)
    except (DeviceOffline, DeviceUnauthorized) as exc:
        turn.control.check()
        raise ChatHalted(HOME_RECEIPT + exc.user_reason) from exc
    if last == "home":
        return "Android 已确认默认桌面在前台。"
    if last != "unknown":
        detail = "设备仍处于锁定状态。" if last == "locked" else "系统桌面尚未显示。"
        steps.update("unverified", effect="unclear", evidence=HOME_RECEIPT + detail)
        raise ChatHalted(HOME_RECEIPT + detail)
    steps.update("verifying", observation=reason + "已转用视觉核验。")


def _home_status(device, remaining, *, query: DesktopQuery, previous_package=None):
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
        if state.kind == "unknown":
            return "unknown", getattr(state, "reason", "") or "系统未能确定桌面窗口。"
        if state.kind not in {"launcher", "launcher_package"}:
            return state.kind, ""
        switched_package = previous_package and state.launcher_package and previous_package != state.launcher_package
        if state.kind == "launcher" and (query == "return_from_app" or switched_package):
            # A Home input took a different activity to the default HOME component.
            return "home", ""
        # A launcher can reuse its HOME component for the app drawer or Overview.
        tree_reader = getattr(device, "read_ui_tree", None)
        tree = tree_reader() if callable(tree_reader) else None
        remaining()
        latest = read(remaining) if tree is not None else state
        remaining()
        if latest != state:
            if latest.kind in {"unknown", "launcher", "launcher_package"}:
                return "unknown", "读取主屏控件期间窗口状态发生变化。"
            return latest.kind, ""
    except (DeviceOffline, DeviceUnauthorized):
        remaining()
        raise
    except DeviceError:
        remaining()
        return "unknown", "系统桌面状态查询未能完成。"
    system_reason = getattr(state, "reason", "")
    if tree is None or any(node.package != state.launcher_package for node in tree.nodes):
        return "unknown", system_reason + "未能取得属于当前启动器的主屏控件。"
    prefix = f"{state.launcher_package}:id/"
    ids = {node.resource_id[len(prefix):] for node in tree.nodes
           if node.package == state.launcher_package and node.resource_id and node.resource_id.startswith(prefix)}
    if ids & {"apps_list_view", "all_apps_container", "overview_panel", "folder_content", "popup_container"}:
        return "launcher_page", ""
    if {"workspace", "hotseat"} <= ids:
        return "home", ""
    return "unknown", system_reason + "当前启动器的控件树未能区分主屏和其他页面。"
