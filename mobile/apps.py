"""Resolve and open applications through the selected Android user's launcher entries."""
import re
import shlex
from collections.abc import Callable
from functools import partial

from mobile.adb import ADB, DeviceError


PACKAGE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")
_LAUNCHER_COMPONENT = re.compile(rf"({PACKAGE_RE.pattern})/[.\w$]+")
_LAUNCHER_INTENT = ("-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER")


class AmbiguousApp(ValueError):
    """Multiple launchable packages have the requested display label."""


class AppLaunchRejected(DeviceError):
    message = "Android 拒绝启动{app}。"

    def reason_for(self, app: str) -> str:
        return self.message.format(app=app)

    @property
    def user_reason(self) -> str:
        return self.reason_for("目标应用")


class _LauncherUnavailable(AppLaunchRejected):
    message = "Android 未找到{app}可用的桌面入口。"


class _LaunchPermissionDenied(AppLaunchRejected):
    message = "Android 不允许通过调试接口启动{app}的桌面入口。"


class AppLaunchUnconfirmed(DeviceError):
    user_reason = "未取得明确的应用启动回执。"


def _launcher_components(adb: ADB, package: str | None = None) -> list[str]:
    scope = ("-p", package) if package else ()
    output = adb.command("shell", "cmd", "package", "query-activities", "--components", "--user", "current",
                         *_LAUNCHER_INTENT, *scope)
    return [match[0] for line in output.decode(errors="replace").splitlines()
            if (match := _LAUNCHER_COMPONENT.fullmatch(line.strip())) and (not package or match[1] == package)]


def _application_labels(listing: bytes) -> dict[str, str]:
    # scrcpy prints one "* name     package" or "- name     package" row
    # per application. A name of 30+ UTF-16 code units wraps its package.
    lines = listing.decode("utf-8", errors="replace").splitlines()
    labels = {}
    for index, line in enumerate(lines):
        if not line.startswith((" * ", " - ")):
            continue
        entry = line[3:]
        if index + 1 < len(lines) and lines[index + 1].startswith(" " * 34):
            name, package = entry, lines[index + 1].strip()
        else:
            fields = entry.rsplit(None, 1)
            if len(fields) != 2:
                continue
            name, package = fields
        if PACKAGE_RE.fullmatch(package):
            if package in labels:
                return {}  # A malformed listing cannot establish the mapping.
            labels[package] = name
    return labels


def resolve_launchable_app(adb: ADB, label: str) -> str | None:
    """Return a unique package for this exact name on the current Android user."""
    label = label.strip()
    if not label:
        return None
    adb.assert_connected()
    try:
        components = _launcher_components(adb)
    except DeviceError:
        # If only the catalog capability failed, screenshot-based navigation
        # is still available. A lost device or exhausted deadline propagates.
        adb.assert_connected()
        return None
    launchable = {component.split("/", 1)[0] for component in components}
    if not launchable:
        return None
    if label in launchable:
        return label
    try:
        labels = _application_labels(adb.app_listing())
    except DeviceError:
        adb.assert_connected()
        return None
    matches = {package for package in launchable if labels.get(package) == label}
    if len(matches) > 1:
        raise AmbiguousApp("Multiple installed apps match the requested label")
    return next(iter(matches), None)


def prepare_launcher_activity(adb: ADB, package: str) -> Callable[[], None]:
    if not PACKAGE_RE.fullmatch(package):
        raise ValueError("Invalid Android package name")
    components = _launcher_components(adb, package)
    if not components:
        raise _LauncherUnavailable()
    # Android's launcher query is ranked. Use its first entry, including activity aliases.
    # A package-only start can miss launcher filters that do not declare CATEGORY_DEFAULT.
    return partial(_start_launcher_component, adb, components[0])


def _start_launcher_component(adb: ADB, component: str) -> None:
    adb.assert_connected()
    try:
        result = adb.command_result("shell", "am", "start", "--user", "current", *_LAUNCHER_INTENT,
                                    "-n", shlex.quote(component))
    except DeviceError as exc:
        raise AppLaunchUnconfirmed() from exc

    # Android may print "Starting: Intent" before it reports a failure on stderr.
    lines = [line.strip().lower() for line in (result.stdout + b"\n" + result.stderr).splitlines()]
    started = any(line.startswith(b"starting: intent") for line in lines)
    permission_errors = (b"securityexception", b"permission denial", b"error: permission denied")
    if any(line.startswith(permission_errors) or b"java.lang.securityexception:" in line for line in lines):
        raise _LaunchPermissionDenied()
    for line in lines:
        if line.startswith((b"error type 3", b"error: activity class", b"error: activity not started, unable to resolve")):
            raise _LauncherUnavailable()
        if line.startswith((b"error: activity", b"error: not allowed to start", b"exception occurred while executing",
                            b"failure")):
            raise AppLaunchRejected()
        if line.startswith(b"warning: activity not started") and not (
            b"delivered to currently running" in line or b"task has been brought to the front" in line
        ):
            raise AppLaunchRejected()
    if result.returncode or not started or any(line.startswith((b"error:", b"exception")) for line in lines):
        raise AppLaunchUnconfirmed()
