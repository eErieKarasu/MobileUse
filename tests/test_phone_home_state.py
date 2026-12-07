from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mobile.desktop import DesktopState, read_desktop_state
from mobile.adb import DeviceOffline
from mobile.device import MobileRuntime
from phone_agent.control import ChatControl, ChatHalted
from runtime.policy import SafetyViolation
from test_phone_chat_runtime import Device, guard_verdict, run_direct_home


LAUNCHER = "example.launcher"
HOME = LAUNCHER + "/.Home"
READER = "example.reader/.Read"


def activity(component, user="0"):
    return f"topResumedActivity=ActivityRecord{{42 u{user} {component} t10}}"


def focused(component):
    return f"  mCurrentFocus=Window{{aa u0 {component}}}"


def visible(component, *, dialog=False):
    result = f"  Window #5 Window{{aa u0 {component}}}:\n    mDisplayId=0 rootTaskId=1\n    mAttrs={{(fillxfill) ty=BASE_APPLICATION}}"
    if dialog:
        result = ("  Window #4 Window{cd u0 floating application}:\n    mDisplayId=0\n"
                  "    mAttrs={(wrapxwrap) ty=APPLICATION_OVERLAY fmt=TRANSLUCENT}\n" + result)
    return result


@pytest.mark.parametrize(("resolved", "resumed", "focus", "lock", "expected"), [
    (HOME, activity(HOME), focused(LAUNCHER + "/" + LAUNCHER + ".Home"), "false", "launcher"),
    (HOME, activity(READER), focused(READER), "false", "away"),
    (HOME, activity(LAUNCHER + "/.Recents"), focused(LAUNCHER + "/.Recents"), "false", "launcher_package"),
    (HOME, activity(HOME), focused("NotificationShade"), "false", "covered"),
    (HOME, activity(HOME), focused(HOME), "true", "locked"),
    (HOME, activity(HOME), focused(HOME), None, "unknown"),
    (HOME, activity(HOME), focused(HOME) + "\n  mCurrentFocus=null", "false", "unknown"),
    (HOME, activity(HOME) + "\n" + activity(HOME, "10"), focused(HOME), "false", "unknown"),
    (HOME, activity(READER), focused(HOME), "false", "unknown"),
    (HOME, activity(HOME), focused(HOME + " EXITING"), "false", "unknown"),
    (HOME, activity(HOME), focused(HOME) + "\n  mFocusedApp=ActivityRecord{ab u0 " + READER + " t1}", "false", "unknown"),
    ("android/com.android.internal.app.ResolverActivity", activity(HOME), focused(HOME), "false", "unknown"),
    ("com.android.intentresolver/.ResolverActivity", activity(HOME), focused(HOME), "false", "unknown"),
])
def test_desktop_state_requires_default_activity_focus_and_unlocked_device(resolved, resumed, focus, lock, expected):
    def command(*args):
        if "resolve-activity" in args:
            assert args[args.index("--user") + 1] == "current" and args[-1] == "android.intent.category.HOME"
            return ("priority=0 match=0x10000\n" + resolved + "\n").encode()
        if args[-2:] == ("activity", "activities"):
            return (resumed + (f"\n  mKeyguardShowing={lock}" if lock else "")).encode()
        if args[-2:] == ("window", "visible"):
            return visible(focus.split(" u0 ")[1].removesuffix("}")).encode()
        assert args[-2:] == ("window", "displays")
        return focus.encode()
    adb = SimpleNamespace(command=command, assert_connected=lambda: None)
    state = read_desktop_state(adb)
    assert state.kind == expected
    if expected == "unknown":
        assert state.reason


def device_with_states(*kinds):
    device = Device()
    device.desktop_state = Mock(side_effect=[DesktopState(kind, LAUNCHER) for kind in kinds])
    device.screenshot = Mock(side_effect=AssertionError("Unexpected screenshot"))
    return device


def launcher_tree(*ids):
    return SimpleNamespace(nodes=[SimpleNamespace(resource_id=LAUNCHER + ":id/" + name, package=LAUNCHER)
                                  for name in ids])


@pytest.mark.parametrize("dump,expected", [
    (visible(HOME, dialog=True), "unknown"),
    ("Permission denial", "launcher_package"),
    (visible(HOME).replace("aa u0", "dd u0"), "unknown"),
    (visible(HOME), "launcher"),
    (visible(HOME, dialog=True).replace("mDisplayId=0", "mDisplayId=1", 1), "launcher"),
    (visible(HOME, dialog=True).replace("ty=APPLICATION_OVERLAY", "ty=STATUS_BAR"), "launcher"),
    (visible(HOME, dialog=True).replace("ty=APPLICATION_OVERLAY", "ty=2038"), "unknown"),
])
def test_opaque_or_transparent_non_focusable_overlay_needs_separate_evidence(dump, expected):
    def command(*args):
        if "resolve-activity" in args:
            return HOME.encode()
        if args[-2:] == ("activity", "activities"):
            return (activity(HOME) + "\n  mKeyguardShowing=false").encode()
        return (focused(HOME) if args[-1] == "displays" else dump).encode()
    adb = SimpleNamespace(command=command, assert_connected=lambda: None)
    assert read_desktop_state(adb).kind == expected


def snapshot_device(activities, windows):
    def command(*args):
        return {"android.intent.category.HOME": HOME, "activities": activities,
                "displays": windows, "visible": visible(HOME)}[args[-1]].encode()
    return SimpleNamespace(command=command, assert_connected=lambda: None)


@pytest.mark.parametrize(("secondary", "top", "expected"), [
    ("  mCurrentFocus=null\n  mFocusedApp=null", "0", "launcher"),
    ("  mCurrentFocus=null\n  mFocusedApp=null", None, "launcher"),
    ("  mFocusedApp=null", "0", "unknown"),
    (focused(READER), "0", "unknown"),
    ("  mCurrentFocus=null", "5", "unknown"),
])
def test_default_display_focus_with_an_attached_virtual_display(secondary, top, expected):
    windows = (f"  Display: mDisplayId=5 (organized)\n{secondary}\n  Display: mDisplayId=0\n"
               + focused(HOME) + "\n  mFocusedApp=ActivityRecord{ab u0 " + HOME + " t1}")
    if top is not None:
        windows += f"\n  mTopFocusedDisplayId={top}"
    activities = ("Display #0 (activities from top to bottom):\n" + activity(HOME)
                  + "\nDisplay #5 (activities from top to bottom):\n  topResumedActivity=null\n  mKeyguardShowing=false")
    assert read_desktop_state(snapshot_device(activities, windows)).kind == expected


@pytest.mark.parametrize(("keyguard", "expected"), [
    ("KeyguardShowing=false AodShowing=false KeyguardGoingAway=false at display=0\n"
     "KeyguardShowing=true AodShowing=true KeyguardGoingAway=false at display=5", "launcher"),
    ("KeyguardShowing=true AodShowing=false KeyguardGoingAway=false at display=0", "locked"),
    ("KeyguardShowing=false AodShowing=true KeyguardGoingAway=false at display=0", "locked"),
    ("KeyguardShowing=false AodShowing=false KeyguardGoingAway=true at display=0", "unknown"),
    ("KeyguardShowing=false AodShowing=false KeyguardGoingAway=false at display=5", "unknown"),
])
def test_keyguard_evidence_belongs_to_the_default_display(keyguard, expected):
    state = read_desktop_state(snapshot_device(activity(HOME) + "\n  " + keyguard, focused(HOME)))
    assert state.kind == expected


@pytest.mark.parametrize("alias_target,state", [(".Home", "launcher"), (".RenamedHome", "launcher_package")])
def test_home_alias_resolves_to_the_actual_activity_without_guessing_from_the_package(alias_target, state):
    def command(*args):
        if "--brief" in args:
            return f"{LAUNCHER}/.Alias".encode()
        if "resolve-activity" in args:
            return (f"ActivityInfo:\n  name={LAUNCHER}.Alias\n  packageName={LAUNCHER}\n"
                    f"  taskAffinity={LAUNCHER} targetActivity={LAUNCHER}{alias_target} persistableMode=0\n"
                    f"  ApplicationInfo:\n    name=bogus.App\n    packageName=bogus\n").encode()
        if args[-1] == "activities":
            return (activity(HOME) + "\n  mKeyguardShowing=false").encode()
        return (focused(HOME) if args[-1] == "displays" else visible(HOME)).encode()
    adb = SimpleNamespace(command=command, assert_connected=lambda: None)
    assert read_desktop_state(adb).kind == state


@pytest.mark.parametrize("scenario", ["foreground_app", "secondary_display", "shade_open", "initial_keyguard_unreported"])
def test_runtime_home_from_another_app_reads_window_details_only_after_the_key(scenario):
    home_key = ("shell", "input", "keyevent", "KEYCODE_HOME")
    activities = ("shell", "dumpsys", "activity", "activities")
    displays = ("shell", "dumpsys", "window", "displays")
    commands, steps = [], []

    def command(*args):
        front = HOME if home_key in commands else READER
        commands.append(args)
        if "resolve-activity" in args:
            assert args[-1] == "android.intent.category.HOME"
            return HOME.encode()
        if args == activities:
            if scenario == "initial_keyguard_unreported" and front == READER:
                return activity(front).encode()
            if scenario == "secondary_display":
                return (activity(front) + "\n  KeyguardShowing=false AodShowing=false "
                        "KeyguardGoingAway=false at display=0").encode()
            return (activity(front) + "\n    mKeyguardShowing=false").encode()
        if args == displays:
            if front == HOME and scenario == "shade_open":
                return focused("NotificationShade").encode()
            if scenario == "secondary_display":
                return ("Display: mDisplayId=0\n" + focused(front) +
                        "\nDisplay: mDisplayId=2\n  mCurrentFocus=null\n  mFocusedApp=null").encode()
            return focused(front).encode()
        if args == home_key:
            return b""
        pytest.fail(f"Unexpected ADB operation during Home: {args}")
    adb = SimpleNamespace(serial="offline", command=command, assert_connected=lambda: None,
                          watch_ui_events=nullcontext)
    device = MobileRuntime(adb)
    device.acquire_input_control = nullcontext
    if scenario == "shade_open":
        with pytest.raises(ChatHalted):
            run_direct_home(device, pytest.fail, steps)
        assert steps[-1]["status"] == "unverified"
    else:
        assert run_direct_home(device, pytest.fail, steps)["status"] == "completed"
        assert steps[-1]["status"] == "verified" and steps[-1]["effect"] == "matched"
    assert commands.count(home_key) == 1
    index = commands.index(home_key)
    before, after = commands[:index], commands[index + 1:]
    assert any("resolve-activity" in command for command in before)
    assert before.count(activities) == 1
    assert not any("window" in command for command in before)
    assert displays in after
    if scenario != "shade_open":
        assert after.count(activities) == after.count(displays) == 1


def test_home_from_an_app_checks_the_new_focused_activity_without_vision():
    device, steps = device_with_states("away", "away", "launcher"), []
    result = run_direct_home(device, pytest.fail, steps)
    assert result["status"] == "completed" and device.calls == ["home"]
    assert steps[-1]["status"] == "verified" and steps[-1]["effect"] == "matched"
    device.screenshot.assert_not_called()


@pytest.mark.parametrize("surface", ["workspace", "apps_list_view", "overview_panel", "folder_content"])
def test_existing_launcher_component_checks_workspace_without_vision(surface):
    device, steps = device_with_states(*(["launcher"] * 4)), []
    device.read_ui_tree = Mock(side_effect=[launcher_tree(surface, "hotseat"), launcher_tree("workspace", "hotseat")])
    assert run_direct_home(device, pytest.fail, steps)["status"] == "completed"
    assert device.calls == ([] if surface == "workspace" else ["home"])
    device.screenshot.assert_not_called()


def test_unknown_state_after_dispatch_gets_only_one_visual_review_without_resending_home():
    device = device_with_states("away", *(["unknown"] * 7))
    device.screenshot = Mock(return_value=device.screen)
    review = Mock(return_value=guard_verdict(True, "已看到主屏工作区。"))
    assert run_direct_home(device, review, [])["status"] == "completed"
    assert device.calls == ["home"] and review.call_args.args[1].move.action == "finish"
    device.screenshot.assert_called_once()
    review.assert_called_once()


def test_incomplete_initial_window_with_known_foreground_needs_no_visual_model_to_return_home():
    device, steps = device_with_states("unknown", "launcher"), []
    device.foreground_package = Mock(return_value="example.reader")
    result = run_direct_home(device, pytest.fail, steps)
    assert result["status"] == "completed" and device.calls == ["home"]
    device.screenshot.assert_not_called()
    device.foreground_package.assert_called_once()


def test_inconclusive_native_home_queries_only_review_the_result_and_explain_why():
    device = device_with_states(*(["unknown"] * 7))
    device.desktop_state.side_effect = None
    device.desktop_state.return_value = DesktopState("unknown", reason="未取得默认显示屏的解锁状态。")
    device.screenshot = Mock(return_value=device.screen)
    review = Mock(return_value=guard_verdict(True, "已看到桌面主屏。"))
    steps = []
    assert run_direct_home(device, review, steps)["status"] == "completed"
    assert device.calls == ["home"] and review.call_args.args[1].move.action == "finish"
    assert steps[-1]["observation"] == "未取得默认显示屏的解锁状态。已转用视觉核验。"
    device.screenshot.assert_called_once()
    review.assert_called_once()


def test_locking_during_tree_read_discards_the_old_workspace():
    device = device_with_states("launcher", "locked")
    device.read_ui_tree = Mock(return_value=launcher_tree("workspace", "hotseat"))
    with pytest.raises(ChatHalted, match="已锁定"):
        run_direct_home(device, pytest.fail, [])
    assert device.calls == []


@pytest.mark.parametrize("state,expected_inputs", [("locked", []), ("covered", ["home"]), ("away", ["home"])])
def test_known_negative_state_never_confirms_completion_from_an_image(state, expected_inputs):
    device, steps = device_with_states(*([state] * 8)), []
    with pytest.raises(ChatHalted):
        run_direct_home(device, pytest.fail, steps)
    assert device.calls == expected_inputs and not any(step["status"] == "verified" for step in steps)
    device.screenshot.assert_not_called()


def test_custom_home_constraint_reaches_pre_dispatch_review():
    device = device_with_states("away")
    device.screenshot = Mock(return_value=device.screen)
    review = Mock(return_value=guard_verdict(False, "存在未保存的草稿。", allow=False))
    with pytest.raises(SafetyViolation):
        run_direct_home(device, review, [], forbidden=["不要离开草稿页面"])
    assert review.call_args.args[2]["extra_forbidden"] == ["不要离开草稿页面"] and not device.calls


def test_disconnect_after_home_preserves_the_receipt():
    device = device_with_states()
    device.desktop_state.side_effect = [DesktopState("away", LAUNCHER), DeviceOffline()]
    with pytest.raises(ChatHalted, match="已向设备发送 Home 键"):
        run_direct_home(device, pytest.fail, [])
    assert device.calls == ["home"]


def test_cancellation_during_last_observation_keeps_home_input_single():
    device, control, steps = device_with_states(), ChatControl(), []
    def state(check):
        if device.calls:
            control.request_stop()
            return DesktopState("launcher", LAUNCHER)
        return DesktopState("away", LAUNCHER)
    device.desktop_state = state
    with pytest.raises(ChatHalted, match="已停止"):
        run_direct_home(device, pytest.fail, steps, control=control)
    assert device.calls == ["home"] and steps[-1]["status"] == "interrupted"


def test_stop_during_a_system_lookup_starts_no_further_commands():
    control = ChatControl()
    def command(*args):
        assert "resolve-activity" in args
        control.request_stop()
        return HOME.encode()
    adb = SimpleNamespace(command=command, assert_connected=lambda: None)
    with pytest.raises(ChatHalted, match="已停止"):
        read_desktop_state(adb, control.check)
