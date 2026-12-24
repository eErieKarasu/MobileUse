"""Resolve and open applications through the selected Android user's launcher entries."""
import re
import shlex
import unicodedata
from collections.abc import Callable
from functools import partial

from mobile.adb import ADB, DeviceError


PACKAGE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")
_LAUNCHER_COMPONENT = re.compile(rf"({PACKAGE_RE.pattern})/[.\w$]+")
_LAUNCHER_INTENT = ("-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER")


class AmbiguousApp(ValueError):
    """Multiple launchable packages have the requested display label."""

    def __init__(self, message, candidates=()):
        super().__init__(message)
        self.candidates = tuple(candidates)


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


def _label_key(name: str) -> str:
    return re.sub(r"[\s·_-]+", "", unicodedata.normalize("NFKC", name).casefold())


def _match_label(label: str, apps: dict[str, str]) -> str | None:
    matches = [pkg for pkg, name in apps.items() if name == label]
    key = _label_key(label)
    if not matches and key and not PACKAGE_RE.fullmatch(label):
        names = {pkg: _label_key(name) for pkg, name in apps.items()}
        matches = [pkg for pkg, name in names.items() if name == key]
        if not matches and len(key) >= 2:
            matches = [pkg for pkg, name in names.items() if name.startswith(key)]
            # Short fragments and unrelated extensions (e.g. a companion app)
            # are not sufficient to launch. A version suffix is unambiguous.
            if len(matches) == 1:
                name = names[matches[0]]
                suffix = name[len(key):]
                if not suffix.isdecimal() and (len(key) < 3 or len(key) * 3 < len(name) * 2):
                    return None
    if len(matches) > 1:
        choices = sorted(f"{apps[pkg]}（{pkg}）" for pkg in matches)
        raise AmbiguousApp("Multiple launchable apps match", choices[:5])
    return matches[0] if matches else None


def resolve_launchable_app(adb: ADB, label: str, *, catalog: dict[str, str] | None = None) -> str | None:
    """Prefer exact package/name, then a unique normalized label or close prefix."""
    label = label.strip()
    if not label:
        return None
    adb.assert_connected()
    # A compact command may be tried as a full name and then as "app + query".
    # A launch still resolves the chosen package's current activity immediately before sending.
    if catalog and not PACKAGE_RE.fullmatch(label):
        return _match_label(label, catalog)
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
    apps = {pkg: labels[pkg] for pkg in launchable & labels.keys()}
    if catalog is not None:
        catalog.update(apps)
    return _match_label(label, apps)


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
