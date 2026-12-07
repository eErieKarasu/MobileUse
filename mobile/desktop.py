"""Read-only evidence about Android's active Home activity and focused window."""
from dataclasses import dataclass
from hashlib import sha256
import re
from typing import Literal

from mobile.adb import ADB, DeviceError, DeviceOffline, DeviceUnauthorized
from mobile.apps import PACKAGE_RE


@dataclass(frozen=True)
class DesktopState:
    kind: Literal["launcher", "launcher_package", "away", "covered", "locked", "unknown"]
    launcher_package: str | None = None
    reason: str = ""


_COMPONENT = re.compile(rf"({PACKAGE_RE.pattern})/([.\w$]+)")
_USER_COMPONENT = re.compile(rf"\bu(\d+)\s+{_COMPONENT.pattern}(?=[\s}}])")
_FOCUSED_ACTIVITY = re.compile(rf"Window\{{[\da-fA-F]+ u(\d+) {_COMPONENT.pattern}\}}")
_VISIBLE_WINDOW = re.compile(r"^\s*Window #\d+ (Window\{[^\n]+\}):\s*$", re.M)
_HOME_INTENT = ("--user", "current", "-a", "android.intent.action.MAIN", "-c", "android.intent.category.HOME")
_RESUMED = re.compile(r"^[ \t]*(?:topResumedActivity|mResumedActivity|ResumedActivity)\s*[:=][^\n]*", re.M)


def _component(package, activity):
    return package, package + activity if activity.startswith(".") else activity


def _active_components(lines):
    result = set()
    for line in lines:
        match = _USER_COMPONENT.search(line)
        if not match:
            return set()
        user, package, activity = match.groups()
        result.add((user, _component(package, activity)))
    return result


def _is_home_alias(details, home, front):
    # ResolveInfo includes nested ApplicationInfo with its own name/package.
    # Use only the ActivityInfo for the exact alias returned by --brief.
    if details.count("ActivityInfo:") != 1:
        return False
    info = details.split("ActivityInfo:", 1)[1].split("ApplicationInfo:", 1)[0]
    names = re.findall(r"^\s*name=([\w.$]+)\s*$", info, re.M)
    packages = re.findall(r"^\s*packageName=([\w.]+)\s*$", info, re.M)
    targets = re.findall(r"\btargetActivity=([\w.$]+)\b", info)
    return (len(names) == len(packages) == len(targets) == 1 and targets[0] != "null"
            and _component(packages[0], names[0]) == home and _component(packages[0], targets[0]) == front)

def _resumed_components(activities):
    parts = re.split(r"^[ \t]*Display #(\d+) \(activities from top to bottom\):[ \t]*$", activities, flags=re.M)
    records = _RESUMED.findall(parts[0])
    for display, section in zip(parts[1::2], parts[2::2]):
        for record in _RESUMED.findall(section):
            # Only disregard null entries explicitly attributed to another display.
            if display != "0" and re.search(r"[:=][ \t]*null[ \t]*$", record):
                continue
            records.append(record)
    return _active_components(records)


def _default_display(windows):
    top = set(re.findall(r"^[ \t]*mTopFocusedDisplayId=(-?\d+)\b", windows, re.M))
    if top and top != {"0"}:
        return "", "当前输入焦点位于其他显示屏。"
    parts = re.split(r"^[ \t]*Display: mDisplayId=(\d+)\b[^\n]*$", windows, flags=re.M)
    if len(parts) == 1:
        return windows, ""
    displays = parts[1::2]
    if (displays.count("0") != 1 or len(set(displays)) != len(displays)
            or re.search(r"^[ \t]*m(?:CurrentFocus|FocusedApp)=", parts[0], re.M)):
        return "", "未能将窗口焦点唯一归属到默认显示屏。"
    for display, section in zip(displays, parts[2::2]):
        if display != "0":
            focus = re.findall(r"^[ \t]*mCurrentFocus=(.*)$", section, re.M)
            if [value.strip() for value in focus] != ["null"]:
                return "", "未能排除其他显示屏也持有窗口焦点。"
    return parts[2::2][displays.index("0")], ""


# Keep only structural fields on the device. Window titles, overlays' names
# and other display dump contents must not accompany an observation.
_WINDOW_FILTER = r"""
s/^[[:blank:]]*(Display: mDisplayId=[0-9]+)([[:space:]].*)?$/\1/p
s/^[[:blank:]]*(mTopFocusedDisplayId=-?[0-9]+)[[:blank:]]*$/\1/p
s/^[[:blank:]]*(DisplayFrames w=[0-9]+ h=[0-9]+ r=(ROTATION_)?[0-9]+)([[:space:]].*)?$/\1/p
/^[[:blank:]]*mCurrentFocus=/ {
  s/^[[:blank:]]*(mCurrentFocus=(Window\{[[:xdigit:]]+ u[0-9]+ [[:alnum:]_.$]+\/[[:alnum:]_.$]+\}|null))[[:blank:]]*$/\1/p
  t
  s/.*/mCurrentFocus=other/p
}
/^[[:blank:]]*mFocusedApp=/ {
  s/^[[:blank:]]*mFocusedApp=ActivityRecord\{[[:xdigit:]]+ (u[0-9]+ [[:alnum:]_.$]+\/[[:alnum:]_.$]+)[[:space:]}].*$/mFocusedApp=\1}/p
  s/^[[:blank:]]*mFocusedApp=null[[:blank:]]*$/mFocusedApp=null/p
}"""


def read_foreground_window(adb: ADB, package: str) -> bytes | None:
    """An opaque default-display window identity, b'' on conflict, None if unsupported."""
    if not PACKAGE_RE.fullmatch(package):
        return b""
    adb.assert_connected()
    try:
        dump = adb.command("exec-out", "dumpsys window displays | sed -nE '" + _WINDOW_FILTER + "'")
    except (DeviceOffline, DeviceUnauthorized):
        raise
    except DeviceError:
        adb.assert_connected()
        return None
    display, conflict = _default_display(dump.decode(errors="replace"))
    if conflict:
        return b""
    apps = re.findall(r"^mFocusedApp=(.*)$", display, re.M)
    active = _active_components(apps)
    if apps and (len(apps) != 1 or {owner for _, (owner, _) in active} != {package}):
        return b""
    focus = re.findall(r"^mCurrentFocus=(.*)$", display, re.M)
    if not focus:
        return None
    window = _FOCUSED_ACTIVITY.fullmatch(focus[0]) if len(focus) == 1 else None
    if not window or window[2] != package:
        return b""
    if active and active != {(window[1], _component(*window.group(2, 3)))}:
        return b""
    geometry = re.findall(r"^DisplayFrames .+$", display, re.M)
    return sha256("\n".join([focus[0], *geometry]).encode()).digest()


# Restrict this read to WindowManager's current/default-display records. Keep
# only geometric fields from the InsetsSource dump, including its visibility.
_BAR_RECT = r"\[-?[0-9]+,-?[0-9]+\]\[-?[0-9]+,-?[0-9]+\]"
_BAR_FILTER = _WINDOW_FILTER + rf"""
s/^[[:blank:]]*WindowInsetsStateController:?[[:blank:]]*$/controller/p
s/^[[:blank:]]*InsetsState:?[[:blank:]]*$/state/p
s/^[[:blank:]]*(Control map|InsetsSourceProviders):[[:blank:]]*$/end_state/p
s/^[[:blank:]]*InsetsSource (id=[[:xdigit:]]+ )?type=(statusBars|navigationBars|ITYPE_STATUS_BAR|ITYPE_NAVIGATION_BAR) frame=({_BAR_RECT})( visibleF(rame|rmae)={_BAR_RECT})? visible=(true|false)([[:space:]].*)?$/bar \2 \3\4 \6/p"""


def visible_system_bars(adb: ADB):
    """Visible default-display system bar rectangles, in screen pixels."""
    try:
        dump = adb.command("exec-out", "dumpsys window displays | sed -nE '" + _BAR_FILTER + "'")
    except (DeviceOffline, DeviceUnauthorized):
        raise
    except DeviceError:
        adb.assert_connected()
        return ()
    filtered = dump.decode(errors="replace")
    if not re.search(r"^Display: mDisplayId=0$", filtered, re.M):
        return ()
    display, conflict = _default_display(filtered)
    if conflict:
        return ()
    # A provider can also dump a cached/overridden InsetsSource for an individual
    # window. Only the display controller's current master InsetsState is authoritative.
    state = re.findall(r"^controller\nstate\n(.*?)(?=^end_state$|\Z)", display, re.M | re.S)
    if len(state) != 1:
        return ()
    bars = set()
    for line in state[0].splitlines():
        if not line.startswith("bar ") or not line.endswith(" true"):
            continue
        rectangles = re.findall(_BAR_RECT, line)
        if rectangles:
            # Android reports an explicit visible frame when clipping the source.
            area = tuple(map(int, re.findall(r"-?\d+", rectangles[-1])))
            if area[0] < area[2] and area[1] < area[3]:
                bars.add(area)
    return tuple(sorted(bars))


def _keyguard_state(activities):
    # The m-prefixed summary refers to display 0. Newer AOSP versions also
    # report a line per display; an auxiliary display cannot override display 0.
    summary = re.findall(r"^[ \t]*m(KeyguardShowing|AodShowing|KeyguardGoingAway)=(true|false)\b", activities, re.M)
    for line in re.findall(r"^[ \t]*KeyguardShowing=[^\n]+\bat display=0[ \t]*$", activities, re.M):
        summary += re.findall(r"\b(KeyguardShowing|AodShowing|KeyguardGoingAway)=(true|false)\b", line)
    if ("KeyguardShowing", "true") in summary or ("AodShowing", "true") in summary:
        return DesktopState("locked")
    if ("KeyguardGoingAway", "true") in summary:
        return DesktopState("unknown", reason="锁屏正在切换。")
    if ("KeyguardShowing", "false") not in summary:
        return DesktopState("unknown", reason="未取得默认显示屏的解锁状态。")
    return None


def _window_coverage(dump, focus):
    # WindowManager lists only visible windows, topmost first. A non-focusable
    # application dialog or overlay can cover Home while it keeps input focus.
    windows = list(_VISIBLE_WINDOW.finditer(dump))
    if not windows:
        return "unavailable"
    for index, window in enumerate(windows):
        end = windows[index + 1].start() if index + 1 < len(windows) else len(dump)
        record = dump[window.end():end]
        display = re.search(r"^\s*mDisplayId=(\d+)\b", record, re.M)
        if not display:
            return "unavailable"
        if display[1] != "0":
            continue
        if window[1] == focus:
            return "clear"
        kind = re.search(r"^\s*mAttrs=\{[^\n]*\bty=([A-Z_0-9]+)\b", record, re.M)
        if not kind:
            return "unavailable"
        if kind[1].isdigit():
            # Application/subwindow ranges and TYPE_APPLICATION_OVERLAY.
            value = int(kind[1])
            if 1 <= value <= 99 or 1000 <= value <= 1999 or value == 2038:
                return "overlay"
            return "unavailable"
        if kind[1].startswith("APPLICATION") or kind[1] in {
                "BASE_APPLICATION", "ACCESSIBILITY_OVERLAY", "SYSTEM_ALERT", "SYSTEM_DIALOG",
                "SYSTEM_ERROR", "SYSTEM_OVERLAY", "KEYGUARD_DIALOG", "INPUT_METHOD", "INPUT_METHOD_DIALOG",
                "PHONE", "PRIORITY_PHONE", "VOICE_INTERACTION", "STATUS_BAR_SUB_PANEL", "STATUS_BAR_PANEL"}:
            return "overlay"
    return "changed"


DesktopQuery = Literal["current", "before_home", "return_from_app"]


def read_desktop_state(adb: ADB, check=None, *, query: DesktopQuery = "current") -> DesktopState:
    """Read just the evidence needed to identify the source or confirm a Home transition."""
    def shell(*args):
        if check:
            check()
        return adb.command("shell", *args).decode(errors="replace")

    if check:
        check()
    adb.assert_connected()
    launcher = shell("cmd", "package", "resolve-activity", "--brief", *_HOME_INTENT)
    # Android's chooser or an unsupported resolve command does not identify a default launcher.
    homes = {_component(*match.groups()) for line in launcher.splitlines()
             if (match := _COMPONENT.fullmatch(line.strip()))
             and match[2].rsplit(".", 1)[-1] not in {"ResolverActivity", "ChooserActivity"}}
    activities = shell("dumpsys", "activity", "activities")
    keyguard = _keyguard_state(activities)
    if keyguard and (keyguard.kind == "locked" or query != "before_home"):
        return keyguard
    if len(homes) != 1:
        return DesktopState("unknown", reason="未能唯一确定当前用户的默认桌面。")
    home, = homes
    resumed = _resumed_components(activities)
    if len(resumed) != 1:
        return DesktopState("unknown", reason="未取得唯一的前台活动。")
    (resumed_user, resumed_activity), = resumed
    current_users = set(re.findall(r"^\s*mCurrentUser(?:Id)?=(\d+)\b", activities, re.M))
    if current_users and current_users != {resumed_user}:
        return DesktopState("unknown", reason="前台活动所属用户与当前用户不一致。")
    if query == "before_home" and resumed_activity[0] != home[0]:
        return DesktopState("away", home[0])
    if keyguard:
        return keyguard
    windows, reason = _default_display(shell("dumpsys", "window", "displays"))
    if reason:
        return DesktopState("unknown", reason=reason)
    focus = re.findall(r"^\s*mCurrentFocus=([^\n]*)", windows, re.M)
    if len(focus) != 1 or not focus[0].strip().startswith("Window{"):
        return DesktopState("unknown", reason="未取得默认显示屏的唯一窗口焦点。")
    if re.search(r"\b(?:Bouncer|Keyguard)\b", focus[0], re.I):
        return DesktopState("locked")
    if re.search(r"\b(?:NotificationShade|StatusBar)\b", focus[0], re.I):
        return DesktopState("covered")
    # A dialog, partially switched activity, or unknown window owner is inconclusive.
    current = _FOCUSED_ACTIVITY.fullmatch(focus[0].strip())
    if not current:
        return DesktopState("unknown", reason="当前焦点窗口未明确对应活动，或窗口正在退出。")
    user, package, activity = current.groups()
    front = _component(package, activity)
    if resumed != {(user, front)}:
        return DesktopState("unknown", reason="焦点窗口与前台活动不一致。")
    app_focus = re.findall(r"^\s*mFocusedApp=([^\n]*)", windows, re.M)
    if app_focus and _active_components(app_focus) != resumed:
        return DesktopState("unknown", reason="系统报告的焦点应用与前台活动不一致。")
    if front[0] != home[0]:
        return DesktopState("away", home[0])

    def focused_on_home():
        return front == home or _is_home_alias(shell("cmd", "package", "resolve-activity", *_HOME_INTENT), home, front)

    if query == "return_from_app" and focused_on_home():
        return DesktopState("launcher", home[0])
    try:
        coverage = _window_coverage(shell("dumpsys", "window", "visible"), focus[0].strip())
    except (DeviceOffline, DeviceUnauthorized):
        raise
    except DeviceError:
        if check:
            check()
        coverage = "unavailable"
    if coverage == "unavailable":
        return DesktopState("launcher_package", home[0], "未取得完整可见窗口列表，需要核对桌面工作区。")
    if coverage == "overlay":
        return DesktopState("unknown", reason="桌面上方有应用窗口或系统浮窗。")
    if coverage == "changed":
        return DesktopState("unknown", reason="桌面焦点窗口已不在当前可见窗口列表中。")
    if query != "return_from_app" and focused_on_home():
        return DesktopState("launcher", home[0])
    return DesktopState("launcher_package", home[0], "当前活动属于桌面应用，需要核对主屏工作区。")
